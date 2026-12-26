"""MJ-REQ-179 boundary controls supplement redaction and budget regressions.

Only a synthetic page double is used; real capture packaging and retention run
against temporary files. These tests do not certify rendered-pixel redaction.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os

import pytest

from services.applications.debug_capture import (
    append_diagnostic_event,
    capture_browser_failure,
    prune_debug_captures,
)


class SyntheticPage:
    url = "https://USER_PRIVATE:PASS_PRIVATE@fixture.example/jobs/PATH_PRIVATE?token=QUERY_PRIVATE#FRAGMENT_PRIVATE"

    def __init__(self, size=16, *, fail=False):
        self.size = size
        self.fail = fail
        self.screenshots = []

    def evaluate(self, *_args):
        raise AssertionError("Unbounded DOM evaluation must not run")

    def locator(self, selector):
        return selector

    def screenshot(self, **kwargs):
        self.screenshots.append(kwargs)
        assert "path" not in kwargs
        if self.fail:
            raise RuntimeError("SCREENSHOT_PRIVATE_MESSAGE")
        return b"X" * self.size


def capture(root, *, page=None, attempt="a" * 32, step="VALIDATE", events=()):
    return capture_browser_failure(
        page, root, attempt_id=attempt, step=step,
        configured_url=SyntheticPage.url,
        error=RuntimeError("ERROR_PRIVATE_MESSAGE"), events=events,
    )


@pytest.mark.parametrize("size,status,present", [
    (5 * 1024 * 1024, "CAPTURED", True),
    (5 * 1024 * 1024 + 1, "OMITTED_SIZE_LIMIT", False),
])
def test_screenshot_exact_size_boundary_and_metadata_agree(tmp_path, size, status, present):
    page = SyntheticPage(size)
    result = capture(tmp_path / "captures", page=page)
    assert result is not None
    metadata = json.loads((result / "metadata.json").read_text())
    assert metadata["screenshot"] == {
        "file": "screenshot.png" if present else None, "status": status,
    }
    assert (result / "screenshot.png").exists() is present
    if present:
        assert (result / "screenshot.png").stat().st_size == size
    assert len(page.screenshots) == 1
    assert 0 < page.screenshots[0]["timeout"] <= 2000
    assert page.screenshots[0]["full_page"] is False


@pytest.mark.parametrize("failure", ["browser", "disk"])
def test_failed_screenshot_removes_partial_file_but_preserves_safe_diagnostics(
        tmp_path, monkeypatch, failure):
    partial = []

    def interrupted_write(path, data):
        path.write_bytes(data[:1])
        partial.append(path)
        raise OSError("SCREENSHOT_PRIVATE_MESSAGE")

    if failure == "disk":
        monkeypatch.setattr("services.applications.debug_capture._write_screenshot", interrupted_write)
    result = capture(tmp_path / "captures", page=SyntheticPage(fail=failure == "browser"))
    assert len(partial) == int(failure == "disk")
    assert result is not None
    metadata = json.loads((result / "metadata.json").read_text())
    assert metadata["screenshot"] == {"file": None, "status": "FAILED"}
    assert not (result / "screenshot.png").exists()
    assert metadata["error"]["type"] == "RuntimeError"
    assert "PRIVATE" not in (result / "metadata.json").read_text()
    assert not list(result.glob("*.tmp"))


def test_persisted_package_revalidates_events_and_omits_private_values(tmp_path):
    events = []
    for source in ("console", "pageerror", "requestfailed"):
        append_diagnostic_event(events, source, SyntheticPage.url, "EVENT_PRIVATE_MESSAGE")
    # Extra fields are not allowed to hitchhike on a valid diagnostic record.
    events[0].update(message="RAW_PRIVATE_MESSAGE", headers={"Authorization": "TOKEN_PRIVATE"})
    events.append({"source": "console", "url": SyntheticPage.url,
                   "message_fingerprint": "INVALID_PRIVATE_DIGEST", "message_length": 30})
    events.append({"source": "SOURCE_PRIVATE", "url": "file:///PATH_PRIVATE",
                   "message_fingerprint": "b" * 64, "message_length": True})
    page = SyntheticPage()
    result = capture(tmp_path / "captures", page=page, step="STEP_PRIVATE", events=events)
    assert result is not None
    metadata = json.loads((result / "metadata.json").read_text())
    dom = json.loads((result / "dom.json").read_text())
    assert metadata["current_step"] == "UNKNOWN"
    assert metadata["current_url"] == "https://fixture.example/:redacted/:redacted"
    assert dom == {
        "status": "OMITTED_UNSUPPORTED_TRANSPORT", "element_counts": {}, "role_counts": {},
        "text_omitted": True, "attributes_omitted": True, "control_values_omitted": True,
    }
    assert len(metadata["diagnostics"]) == 4
    assert [item["source"] for item in metadata["diagnostics"]] == [
        "console", "pageerror", "requestfailed", "unknown",
    ]
    for item in metadata["diagnostics"]:
        assert set(item) == {"source", "url", "message_fingerprint", "message_length"}
        assert len(item["message_fingerprint"]) == 64
    assert metadata["diagnostics"][-1]["message_length"] == 0  # bool is not a byte count
    assert metadata["diagnostics"][-1]["url"] == ""
    assert set(metadata["error"]) == {"type", "message_fingerprint", "message_length"}
    assert metadata["diagnostics"][0]["message_fingerprint"] != hashlib.sha256(
        b"EVENT_PRIVATE_MESSAGE").hexdigest()  # not a dictionary-attackable plain digest
    for path in result.iterdir():
        assert b"PRIVATE" not in path.read_bytes()


def test_message_and_event_caps_apply_to_persisted_capture(tmp_path):
    events = []
    for index in range(51):
        append_diagnostic_event(events, "requestfailed", SyntheticPage.url, "x" * 70000 + str(index))
    assert len(events) == 50
    assert all(item["message_length"] == 65536 for item in events)
    result = capture(tmp_path / "captures", events=events)
    assert result is not None
    metadata = json.loads((result / "metadata.json").read_text())
    assert len(metadata["diagnostics"]) == 50
    assert metadata["screenshot"] == {"file": None, "status": "UNAVAILABLE"}
    assert metadata["current_step"] == "VALIDATE"
    assert metadata["retention_days"] == 30
    assert metadata["max_captures_per_application"] == 20


@pytest.mark.parametrize("attempt", [None, "", "../escape", "a" * 31, "a" * 33,
                                     "A" * 32, "a" * 32 + "/child", "a" * 32 + "\n"])
def test_unsafe_attempt_never_creates_a_capture_or_touches_page(tmp_path, attempt):
    root = tmp_path / "captures"
    page = SyntheticPage()
    assert capture(root, page=page, attempt=attempt) is None
    assert not root.exists()
    assert page.screenshots == []
    assert list(tmp_path.iterdir()) == []


def test_file_root_and_existing_attempt_are_preserved_without_overwrite(tmp_path):
    root_file = tmp_path / "not-a-directory"
    root_file.write_bytes(b"PRESERVE_ROOT")
    assert capture(root_file, page=SyntheticPage()) is None
    assert root_file.read_bytes() == b"PRESERVE_ROOT"
    root = tmp_path / "captures"
    occupied = root / ("a" * 32)
    occupied.mkdir(parents=True)
    marker = occupied / "metadata.json"
    marker.write_bytes(b"PRESERVE_EXISTING_ATTEMPT")
    page = SyntheticPage()
    assert capture(root, page=page) is None
    assert marker.read_bytes() == b"PRESERVE_EXISTING_ATTEMPT"
    assert list(occupied.iterdir()) == [marker]
    assert page.screenshots == []


def test_retention_age_boundary_preserves_exact_cutoff_and_unknown_paths(tmp_path):
    now = datetime(2026, 10, 24, 12, tzinfo=timezone.utc)
    cutoff = now - timedelta(days=30)
    root = tmp_path / "captures"
    root.mkdir()
    paths = {}
    for name, timestamp in (("a" * 32, cutoff - timedelta(seconds=1)),
                            ("b" * 32, cutoff), ("c" * 32, cutoff + timedelta(seconds=1)),
                            ("manual-notes", cutoff - timedelta(days=1)),
                            ("E" * 32, cutoff - timedelta(days=1))):
        child = root / name
        child.mkdir()
        (child / "keep.txt").write_bytes(b"SYNTHETIC_PRESERVE")
        os.utime(child, (timestamp.timestamp(), timestamp.timestamp()))
        paths[name] = child
    unknown_file = root / ("d" * 32)
    unknown_file.write_bytes(b"NOT_AN_ATTEMPT_DIRECTORY")
    assert prune_debug_captures(root, now=now) == ["a" * 32]
    assert not paths["a" * 32].exists()
    for name in ("b" * 32, "c" * 32, "manual-notes", "E" * 32):
        assert (paths[name] / "keep.txt").read_bytes() == b"SYNTHETIC_PRESERVE"
    assert unknown_file.read_bytes() == b"NOT_AN_ATTEMPT_DIRECTORY"


@pytest.mark.parametrize("link_at_root", [True, False])
def test_symlink_paths_never_redirect_capture_or_pruning(tmp_path, link_at_root):
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "preserve.txt"
    marker.write_bytes(b"OUTSIDE_PRESERVE")
    root = tmp_path / "captures"
    if not link_at_root:
        root.mkdir()
    link = root if link_at_root else root / ("a" * 32)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Directory symlink creation unavailable: {type(error).__name__}")
    page = SyntheticPage()
    assert capture(root, page=page) is None
    assert prune_debug_captures(root) == []
    assert page.screenshots == []
    assert link.is_symlink()
    assert list(outside.iterdir()) == [marker]
    assert marker.read_bytes() == b"OUTSIDE_PRESERVE"


def test_retention_count_twenty_keeps_all_and_twenty_one_removes_only_oldest(tmp_path):
    now = datetime(2026, 10, 24, 12, tzinfo=timezone.utc)
    root = tmp_path / "captures"
    root.mkdir()
    for index in range(20):
        child = root / f"{index:032x}"
        child.mkdir()
        timestamp = (now - timedelta(seconds=20-index)).timestamp()
        os.utime(child, (timestamp, timestamp))
    assert prune_debug_captures(root, now=now) == []
    newest = root / f"{20:032x}"
    newest.mkdir()
    os.utime(newest, (now.timestamp(), now.timestamp()))
    assert prune_debug_captures(root, now=now) == ["0" * 32]
    assert {p.name for p in root.iterdir()} == {f"{index:032x}" for index in range(1, 21)}
