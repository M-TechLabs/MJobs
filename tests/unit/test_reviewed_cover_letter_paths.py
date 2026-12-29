"""Application and artifact names must stay inside reviewed document storage."""

import hashlib
from unittest.mock import patch

import pytest

from services.documents import reviewed_cover_letter as review


@pytest.mark.parametrize("windows", [False, True])
def test_review_rejects_outside_application_before_inspection(tmp_path, windows):
    with (patch.object(review, "_uses_windows_confined_reader", return_value=windows),
          patch.object(review, "_has_reparse_component") as inspect):
        with pytest.raises(review.ReviewedCoverLetterError, match="COVER_LETTER_REVIEW_PATH_INVALID"):
            review._validate_saved_artifacts(tmp_path, "../" + "a" * 64, {})
        inspect.assert_not_called()


@pytest.mark.parametrize("name", [
    "../outside.txt", "review/../../outside.txt", "/outside.txt", r"..\outside.txt",
    "C:/outside.txt", "review/C:outside.txt", "review/.. /outside.txt",
    "review/./letter.txt", "review//letter.txt", "review/letter.txt:stream",
    "review/letter.txt\x00", "", None,
])
def test_rejects_invalid_artifact_before_inspecting_any_component(tmp_path, name):
    with patch.object(review, "_has_reparse_component", return_value=False) as inspect:
        with pytest.raises(review.ReviewedCoverLetterError, match="COVER_LETTER_REVIEW_PATH_INVALID"):
            review._saved_artifact_path(tmp_path, name)
        inspect.assert_not_called()


@pytest.mark.parametrize("reader", [
    review._read_confined_artifact_posix, review._read_confined_artifact_windows,
])
@pytest.mark.parametrize("name", ["../outside.txt", "review/C:outside.txt", "/outside.txt"])
def test_confined_readers_reject_outside_names_before_open(tmp_path, reader, name):
    with pytest.raises(review.ReviewedCoverLetterError, match="COVER_LETTER_REVIEW_PATH_INVALID"):
        reader(tmp_path, name)


def test_native_reader_accepts_nested_reviewed_files_with_matching_hashes(tmp_path):
    application_id = "0" * 63 + "1"
    directory = "1/reviewed-" + "b" * 64
    root = tmp_path / application_id
    (root / directory).mkdir(parents=True)
    record = {"files": {}, "sha256": {}}
    for extension in ("docx", "pdf", "txt"):
        name = f"{directory}/cover-letter.{extension}"
        data = f"synthetic {extension}".encode()
        (root / name).write_bytes(data)
        record["files"][extension] = name
        record["sha256"][extension] = hashlib.sha256(data).hexdigest()
    review._validate_saved_artifacts(tmp_path, application_id, record)
