"""Real Windows temporary files: secret files become owner-only before use.

Every fixture is a temporary file created by this test, under pytest's
temporary directory. No real .env, token or password file is read or changed.
"""
import json
import logging
import os
import stat
import subprocess
from types import SimpleNamespace

import pytest

from cli import init_env
from services.applications import debug_capture as debug_capture_module
from services.applications.debug_capture import capture_browser_failure
from services.documents import private_storage
from services.notifications import configuration as subject
from services.notifications.contract import NotificationError
from tests.unit.test_notification_configuration import config_data, email_config_data

_WINDOWS_ONLY_REASON = "Native Windows owner-only file ACL check"
pytestmark = pytest.mark.skipif(
    os.name != "nt", reason=_WINDOWS_ONLY_REASON,
)

LOGGER = "services.notifications.credential_acl"


def _broaden_acl(path):
    subprocess.run(
        ["icacls", str(path), "/grant", "*S-1-1-0:(R)"],
        capture_output=True, text=True, check=True, timeout=30,
    )


def _acl_state(path):
    import msvcrt

    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        handle = msvcrt.get_osfhandle(descriptor)
        advapi, kernel, wintypes = private_storage._win32()
        owner, trustees = private_storage._dacl_sid_sets(handle)
        current = private_storage._token_user_sid(advapi, kernel, wintypes)
        return private_storage.file_handle_acl_verdict(handle), owner == current, trustees, current
    finally:
        os.close(descriptor)


def _assert_owner_only(path):
    verdict, owner_is_current, trustees, current = _acl_state(path)
    assert verdict == "private"
    assert owner_is_current
    assert trustees == [(0, 0, current)]


def _secret_file(tmp_path, name, raw):
    path = tmp_path / name
    path.write_bytes(raw)
    _broaden_acl(path)
    assert _acl_state(path)[0] == "broad"
    return path


def _reader(tmp_path, kind, path):
    if kind == "token":
        config = subject.parse_config(config_data(tmp_path, token_file=str(path)))
        return lambda: subject.read_token(config, environ={})
    config = subject.parse_config(email_config_data(
        tmp_path, smtp_password_env="", smtp_password_file=str(path),
    ))
    return lambda: subject.read_smtp_password(config, environ={})


def _fail_with(error):
    def fail(_descriptor):
        raise error

    return fail


@pytest.mark.parametrize("kind,expected", [
    ("token", "synthetic_secret"),
    ("smtp", "synthetic_password"),
])
def test_notification_secret_file_is_restricted_before_read(tmp_path, caplog, kind, expected):
    path = _secret_file(tmp_path, "synthetic-credential", expected.encode("ascii"))
    read = _reader(tmp_path, kind, path)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert read() == expected
    assert path.read_bytes() == expected.encode("ascii")
    _assert_owner_only(path)
    assert expected not in caplog.text
    assert str(tmp_path) not in caplog.text


@pytest.mark.parametrize("kind", ["token", "smtp"])
def test_notification_acl_failure_refuses_credential_without_leaking(tmp_path, caplog, kind):
    canary = "SYNTHETIC_SECRET_CANARY"
    path = _secret_file(tmp_path, "synthetic-credential", canary.encode("ascii"))
    read = _reader(tmp_path, kind, path)
    with (
        pytest.MonkeyPatch.context() as monkeypatch,
        caplog.at_level(logging.WARNING, logger=LOGGER),
    ):
        monkeypatch.setattr(
            private_storage, "restrict_file_descriptor_to_current_user",
            _fail_with(OSError(f"{path} {canary} synthetic ACL failure")),
        )
        with pytest.raises(NotificationError, match="^NOTIFICATION_CREDENTIAL_UNAVAILABLE$"):
            read()
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert "NOTIFICATION_CREDENTIAL_ACL_FAILED" in messages[0]
    assert canary not in messages[0]
    assert str(tmp_path) not in messages[0]
    assert path.read_bytes() == canary.encode("ascii")
    assert _acl_state(path)[0] == "broad"


def test_init_env_created_and_existing_temp_files_are_owner_only(tmp_path):
    created = tmp_path / "created.env"
    assert init_env.initialize(
        created,
        secret_factory=lambda _size: "synthetic-secret",
        encryption_key_factory=lambda size: b"k" * size,
    )
    assert "synthetic-secret" in created.read_text(encoding="utf-8")
    _assert_owner_only(created)
    assert list(tmp_path.glob("created.env.init-*.tmp")) == []

    existing = tmp_path / "existing.env"
    existing.write_bytes(b"EXISTING_PRIVATE_CONFIGURATION\n")
    _broaden_acl(existing)
    assert _acl_state(existing)[0] == "broad"
    assert not init_env.initialize(
        existing,
        secret_factory=_fail_with(AssertionError("must not generate")),
        encryption_key_factory=_fail_with(AssertionError("must not generate")),
    )
    assert existing.read_bytes() == b"EXISTING_PRIVATE_CONFIGURATION\n"
    _assert_owner_only(existing)
    assert list(tmp_path.glob("existing.env.init-*.tmp")) == []


def test_init_env_acl_failure_leaves_no_configuration_and_reports_fixed_message(tmp_path, capsys):
    destination = tmp_path / ".env"
    failure = OSError(f"{destination} SYNTHETIC_SECRET_CANARY synthetic ACL failure")
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            init_env, "_restrict_windows_descriptor",
            _fail_with(failure),
        )
        with pytest.raises(init_env.PrivateConfigurationError) as raised:
            init_env.initialize(
                destination,
                secret_factory=lambda _size: "synthetic-secret",
                encryption_key_factory=lambda size: b"k" * size,
            )
        assert not destination.exists()
        assert list(tmp_path.glob(".env.init-*.tmp")) == []
        assert str(destination) not in str(raised.value)
        assert "SYNTHETIC_SECRET_CANARY" not in str(raised.value)

        monkeypatch.setattr(init_env, "ROOT", tmp_path)
        assert init_env.main() == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Unable to restrict .env Windows permissions" in captured.err
        assert not destination.exists()
        assert str(destination) not in captured.err
        assert "SYNTHETIC_SECRET_CANARY" not in captured.err


def test_init_env_existing_acl_failure_preserves_bytes_and_fails(tmp_path):
    existing = tmp_path / "existing.env"
    existing.write_bytes(b"SYNTHETIC_EXISTING_BYTES\n")
    _broaden_acl(existing)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            init_env, "_restrict_windows_descriptor",
            _fail_with(OSError("synthetic")),
        )
        with pytest.raises(init_env.PrivateConfigurationError):
            init_env.initialize(existing)
    assert existing.read_bytes() == b"SYNTHETIC_EXISTING_BYTES\n"
    assert list(tmp_path.glob("existing.env.init-*.tmp")) == []


def test_debug_capture_directories_and_artifacts_have_private_acls(tmp_path):
    class Page:
        url = "https://example.test/apply"

        def locator(self, _selector):
            return object()

        def screenshot(self, **kwargs):
            assert "path" not in kwargs
            return b"synthetic-redacted-screenshot"

    root = tmp_path / "debug-captures"
    target = capture_browser_failure(
        Page(), root, attempt_id="c" * 32, step="DETECT_FORM",
        configured_url="https://example.test/apply",
        error=RuntimeError("SYNTHETIC_PRIVATE_FAILURE"),
    )

    assert target is not None
    private_storage.require_private_directory(root)
    private_storage.require_private_directory(target)
    assert (target / "screenshot.png").read_bytes() == b"synthetic-redacted-screenshot"
    for artifact in target.iterdir():
        _assert_owner_only(artifact)


def test_debug_capture_migrates_existing_broad_tree_without_removing_data(tmp_path):
    root = tmp_path / "debug-captures"
    private_storage.create_private_directory(root)
    legacy = root / ("d" * 32)
    private_storage.create_private_directory(legacy)
    marker = legacy / "metadata.json"
    marker.write_bytes(b'{"legacy":"preserved"}\n')
    _broaden_acl(root)
    _broaden_acl(legacy)
    _broaden_acl(marker)
    with pytest.raises(private_storage.PrivateStorageError):
        private_storage.require_private_directory(root)
    assert _acl_state(marker)[0] == "broad"

    target = capture_browser_failure(
        None, root, attempt_id="e" * 32, step="DETECT_FORM",
        configured_url="https://example.test/apply",
        error=RuntimeError("SYNTHETIC_PRIVATE_FAILURE"),
    )

    assert target is not None
    assert marker.read_bytes() == b'{"legacy":"preserved"}\n'
    private_storage.require_private_directory(root)
    private_storage.require_private_directory(legacy)
    _assert_owner_only(marker)


def test_debug_capture_migration_restriction_failure_preserves_existing_broad_tree(tmp_path):
    root = tmp_path / "debug-captures"
    private_storage.create_private_directory(root)
    marker = root / "marker.bin"
    marker.write_bytes(b"SYNTHETIC_PRESERVE")
    _broaden_acl(root)
    _broaden_acl(marker)
    assert _acl_state(marker)[0] == "broad"
    with pytest.MonkeyPatch.context() as monkeypatch:
        def fail(_path):
            raise private_storage.PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

        monkeypatch.setattr(
            debug_capture_module, "restrict_directory_path_to_current_user", fail,
        )
        target = capture_browser_failure(
            None, root, attempt_id="a" * 32, step="DETECT_FORM",
            configured_url="https://example.test/apply",
            error=RuntimeError("SYNTHETIC_PRIVATE_FAILURE"),
        )
    assert target is None
    assert marker.read_bytes() == b"SYNTHETIC_PRESERVE"
    assert _acl_state(marker)[0] == "broad"
    assert not (root / ("a" * 32)).exists()
    with pytest.raises(private_storage.PrivateStorageError):
        private_storage.require_private_directory(root)


def test_debug_capture_hardlinked_screenshot_destination_is_not_followed_with_private_metadata(
        tmp_path, monkeypatch):
    external = tmp_path / "external-screenshot.bin"
    external.write_bytes(b"SYNTHETIC_EXTERNAL_SCREENSHOT")
    _broaden_acl(external)

    class Page:
        url = "https://example.test/apply"

        def __init__(self):
            self.calls = []

        def locator(self, _selector):
            return object()

        def screenshot(self, **kwargs):
            assert "path" not in kwargs
            self.calls.append(kwargs)
            return b"synthetic-redacted-screenshot"

    root = tmp_path / "debug-captures"
    original_create_attempt = debug_capture_module._create_capture_attempt
    planted = []

    def plant_hardlink(path):
        original_create_attempt(path)
        os.link(external, path / "screenshot.png")
        assert external.stat().st_nlink == 2
        planted.append(True)

    page = Page()
    with monkeypatch.context() as patch:
        patch.setattr(debug_capture_module, "_create_capture_attempt", plant_hardlink)
        target = capture_browser_failure(
            page, root, attempt_id="b" * 32, step="DETECT_FORM",
            configured_url="https://example.test/apply",
            error=RuntimeError("SYNTHETIC_PRIVATE_FAILURE"),
        )

    assert planted == [True]
    assert target is not None
    assert len(page.calls) == 1
    metadata = json.loads((target / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["screenshot"] == {"file": "screenshot.png", "status": "CAPTURED"}
    screenshot = target / "screenshot.png"
    assert screenshot.read_bytes() == b"synthetic-redacted-screenshot"
    assert not screenshot.samefile(external)
    assert external.read_bytes() == b"SYNTHETIC_EXTERNAL_SCREENSHOT"
    assert external.stat().st_nlink == 1
    assert _acl_state(external)[0] == "broad"
    _assert_owner_only(screenshot)
    private_storage.require_private_directory(root)
    private_storage.require_private_directory(target)
    for artifact in target.iterdir():
        _assert_owner_only(artifact)


def test_restrict_directory_path_refuses_regular_file_without_mutation(tmp_path):
    target = tmp_path / "synthetic-file.bin"
    target.write_bytes(b"SYNTHETIC_FILE_BYTES")
    _broaden_acl(target)
    assert _acl_state(target)[0] == "broad"
    with pytest.raises(
        private_storage.PrivateStorageError, match="^DOCUMENT_STORAGE_NOT_PRIVATE$",
    ):
        private_storage.restrict_directory_path_to_current_user(target)
    assert target.read_bytes() == b"SYNTHETIC_FILE_BYTES"
    assert _acl_state(target)[0] == "broad"


def test_create_private_directory_create_only_refuses_existing_broad_leaf_without_repair(tmp_path):
    target = tmp_path / "existing-broad"
    target.mkdir()
    marker = target / "marker.bin"
    marker.write_bytes(b"SYNTHETIC_MARKER")
    _broaden_acl(target)
    with pytest.raises(
        private_storage.PrivateStorageCreationError,
        match="^DOCUMENT_STORAGE_NOT_PRIVATE$",
    ):
        private_storage.create_private_directory(target, create_only=True)
    with pytest.raises(private_storage.PrivateStorageError):
        private_storage.require_private_directory(target)
    assert marker.read_bytes() == b"SYNTHETIC_MARKER"


def test_restrict_file_descriptor_rejects_invalid_descriptor_values():
    for descriptor in (-1, "not-a-descriptor", 1.5, None):
        with pytest.raises(
            private_storage.PrivateStorageError, match="^PRIVATE_FILE_ACL_FAILED$",
        ):
            private_storage.restrict_file_descriptor_to_current_user(descriptor)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory"])
def test_init_env_existing_windows_link_or_directory_fails_closed(tmp_path, capsys, kind):
    destination = tmp_path / ".env"
    target = tmp_path / "synthetic-target.env"
    target.write_bytes(b"SYNTHETIC_TARGET_CONFIGURATION\n")
    _broaden_acl(target)
    if kind == "symlink":
        try:
            destination.symlink_to(target)
        except OSError as error:
            pytest.skip(f"symlink fixture unavailable: {type(error).__name__}")
    elif kind == "hardlink":
        os.link(target, destination)
    else:
        destination.mkdir()

    message = (
        "Unable to restrict .env Windows permissions to the current user account"
    )
    with pytest.raises(init_env.PrivateConfigurationError) as raised:
        init_env.initialize(
            destination,
            secret_factory=_fail_with(AssertionError("must not generate")),
            encryption_key_factory=_fail_with(AssertionError("must not generate")),
        )
    assert message in str(raised.value)
    assert str(tmp_path) not in str(raised.value)
    assert "SYNTHETIC_TARGET_CONFIGURATION" not in str(raised.value)
    assert target.read_bytes() == b"SYNTHETIC_TARGET_CONFIGURATION\n"
    if kind == "symlink":
        assert destination.is_symlink()
        assert _acl_state(target)[0] == "broad"
    elif kind == "hardlink":
        assert destination.samefile(target)
        assert _acl_state(target)[0] == "broad"
    else:
        assert destination.is_dir()
    assert list(tmp_path.glob(".env.init-*.tmp")) == []

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(init_env, "ROOT", tmp_path)
        assert init_env.main() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert message in captured.err
    assert str(tmp_path) not in captured.err


@pytest.mark.parametrize("changes", [
    {"st_mode": stat.S_IFLNK | 0o777},
    {"st_file_attributes": 0x400},
    {"st_nlink": 2},
    {"st_mode": stat.S_IFDIR | 0o700},
])
def test_init_env_windows_nonregular_metadata_fails_closed(tmp_path, changes):
    destination = tmp_path / ".env"
    destination.write_bytes(b"SYNTHETIC_EXISTING_CONFIGURATION\n")
    real = destination.lstat()
    fields = {name: getattr(real, name) for name in (
        "st_mode", "st_nlink", "st_dev", "st_ino", "st_size", "st_uid",
        "st_mtime_ns", "st_ctime_ns",
    )}
    fields["st_file_attributes"] = getattr(real, "st_file_attributes", 0)
    synthetic = SimpleNamespace(**{**fields, **changes})
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(init_env.os, "lstat", lambda _path: synthetic)
        with pytest.raises(init_env.PrivateConfigurationError) as raised:
            init_env.initialize(destination)
    assert "Unable to restrict .env Windows permissions" in str(raised.value)
    assert str(tmp_path) not in str(raised.value)
    assert destination.read_bytes() == b"SYNTHETIC_EXISTING_CONFIGURATION\n"
    assert list(tmp_path.glob(".env.init-*.tmp")) == []
