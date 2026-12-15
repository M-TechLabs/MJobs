import pytest

from services.data_export import _csv_cell
from services.sheets_tracker_preview import (
    DEFAULT_HEADERS,
    SheetsTrackerPreviewError,
    build_sheets_tracker_preview,
)


def app(company="Example Co", title="Analyst", url="https://jobs.example.test/jobs/1",
        **changes):
    row = {
        "company": company,
        "title": title,
        "application_url": url,
        "state": "PREPARED",
        "created_at": "2026-12-15T10:00:00+00:00",
        "submitted_at": None,
        # These fields must never be copied to a tracker preview.
        "target": "PRIVATE_TARGET",
        "provider": "PRIVATE_PROVIDER",
    }
    row.update(changes)
    return row


def preview(headers, rows, applications):
    return build_sheets_tracker_preview(
        headers, rows, applications, cell_sanitizer=_csv_cell,
    )


def test_empty_snapshot_gets_safe_default_headers_and_formula_safe_proposals():
    result = preview([], [], [app(company="=Example Co")])

    assert result["preview_only"] is True
    assert result["default_headers"] == list(DEFAULT_HEADERS)
    assert result["preserved_header_count"] == len(DEFAULT_HEADERS)
    assert result["header_mapping"] == {
        "company": 0, "title": 1, "application_url": 2,
        "state": 3, "created_at": 4, "submitted_at": 5,
    }
    assert result["proposed_rows"][0]["cells"] == [
        "'=Example Co", "Analyst", "https://jobs.example.test/jobs/1",
        "PREPARED", "2026-12-15T10:00:00+00:00", "",
    ]


def test_reordered_and_extra_headers_are_preserved_without_echoing_external_cells():
    secret_note = "SYNTHETIC_UNRELATED_EXTERNAL_NOTE"
    result = preview(
        ["Status", "Private Notes", "Job title", "Company", "Extra", "Job URL"],
        [["old", secret_note, "Different role", "Different Co", "unrelated", ""]],
        [app()],
    )

    proposal = result["proposed_rows"][0]["cells"]
    assert result["header_mapping"]["title"] == 2
    assert result["header_mapping"]["company"] == 3
    assert result["header_mapping"]["application_url"] == 5
    assert result["preserved_header_count"] == 6
    assert proposal == [
        "PREPARED", "", "Analyst", "Example Co", "",
        "https://jobs.example.test/jobs/1",
    ]
    assert secret_note not in repr(result)
    assert "PRIVATE_TARGET" not in repr(result)
    assert "PRIVATE_PROVIDER" not in repr(result)


def test_canonical_url_matches_first_and_ambiguous_url_rows_are_held():
    headers = ["Company", "Title", "Application URL", "Notes"]
    application = app(url="https://JOBS.example.test/jobs/1/?utm_source=mail")
    unique = preview(
        headers,
        [["Other Co", "Other role", "https://jobs.example.test/jobs/1", "NO_ECHO"],
         ["Example Co", "Analyst", "https://different.example.test/job", "FALLBACK_DECOY"]],
        [application],
    )
    assert unique["proposed_rows"] == []
    assert unique["decisions"][0] == {
        "application_index": 0, "decision": "MATCHED",
        "reason": "CANONICAL_URL_MATCH", "existing_row_indexes": [0],
    }

    ambiguous = preview(
        headers,
        [["A", "B", "https://jobs.example.test/jobs/1?ref=one", "NO_ECHO"],
         ["C", "D", "https://jobs.example.test/jobs/1/", "ALSO_NO_ECHO"]],
        [application],
    )
    assert ambiguous["proposed_rows"] == []
    assert ambiguous["decisions"][0]["decision"] == "HELD"
    assert ambiguous["decisions"][0]["reason"] == "AMBIGUOUS_CANONICAL_URL"
    assert ambiguous["decisions"][0]["existing_row_indexes"] == [0, 1]
    assert "NO_ECHO" not in repr(ambiguous)


def test_ambiguous_identity_headers_hold_new_rows():
    result = preview(
        ["Company", "Title", "Application URL", "Job URL"], [], [app()],
    )
    assert result["proposed_rows"] == []
    assert result["ambiguous_header_fields"] == ["application_url"]
    assert result["decisions"][0]["decision"] == "HELD"
    assert result["decisions"][0]["reason"] == "AMBIGUOUS_HEADER_MAPPING"


def test_company_title_fallback_is_unique_and_holds_conflict_or_ambiguity():
    headers = ["Company", "Title", "Application URL"]
    application = app(company="  Example   Co ", title="ANALYST")
    unique = preview(headers, [["example co", "Analyst", ""]], [application])
    assert unique["proposed_rows"] == []
    assert unique["decisions"][0]["reason"] == "UNIQUE_COMPANY_TITLE_FALLBACK"

    conflict = preview(
        headers,
        [["Example Co", "Analyst", "https://different.example.test/job"]],
        [application],
    )
    assert conflict["proposed_rows"] == []
    assert conflict["decisions"][0]["decision"] == "HELD"
    assert conflict["decisions"][0]["reason"] == "CONFLICTING_KNOWN_URL"

    ambiguous = preview(
        headers,
        [["Example Co", "Analyst", ""], ["example co", " analyst ", ""]],
        [application],
    )
    assert ambiguous["proposed_rows"] == []
    assert ambiguous["decisions"][0]["reason"] == "AMBIGUOUS_COMPANY_TITLE"
    assert ambiguous["decisions"][0]["existing_row_indexes"] == [0, 1]


def test_proposed_rows_are_deduplicated_without_collapsing_different_known_urls():
    headers = ["Company", "Title", "Application URL"]
    result = preview(headers, [], [
        app(url="https://jobs.example.test/jobs/1"),
        app(url="https://jobs.example.test/jobs/1?utm_source=other"),
        app(url="https://jobs.example.test/jobs/2"),
    ])

    assert [row["application_index"] for row in result["proposed_rows"]] == [0, 2]
    assert result["decisions"][1]["decision"] == "SUPPRESSED"
    assert result["decisions"][1]["reason"] == "DUPLICATE_PROPOSED_APPLICATION"
    assert result["decisions"][1]["prior_application_indexes"] == [0]


def test_snapshot_shape_and_count_bounds_fail_closed():
    with pytest.raises(SheetsTrackerPreviewError) as error:
        preview([], [["data"]], [app()])
    assert error.value.code == "PREVIEW_INVALID_SNAPSHOT"

    with pytest.raises(SheetsTrackerPreviewError) as error:
        preview(["Company"] * 65, [], [app()])
    assert error.value.code == "PREVIEW_TOO_LARGE"

    with pytest.raises(SheetsTrackerPreviewError) as error:
        preview(["Company", "Title"], [["x", {"nested": "invalid"}]], [app()])
    assert error.value.code == "PREVIEW_INVALID_SNAPSHOT"


def test_existing_urls_are_canonicalized_once_not_per_application(monkeypatch):
    # Bounded-work regression: canonicalization must scale with existing cells plus
    # proposals (linear), not with applications times existing rows (quadratic).
    import services.sheets_tracker_preview as tracker

    calls = {"count": 0}
    original = tracker.canonical_application_url

    def counting(value):
        calls["count"] += 1
        return original(value)

    monkeypatch.setattr(tracker, "canonical_application_url", counting)
    size = 200
    headers = ["Company", "Title", "Application URL"]
    rows = [[f"Existing {i}", f"Role {i}", f"https://jobs.example.test/existing/{i}"]
            for i in range(size)]
    applications = [app(company=f"New {j}", title="Role", url=f"https://new.example.test/{j}")
                    for j in range(size)]

    result = preview(headers, rows, applications)

    assert len(result["proposed_rows"]) == size
    assert calls["count"] <= 2 * size


def test_identity_fallback_duplicates_keep_application_order_and_url_precedence():
    headers = ["Company", "Title", "Application URL"]
    result = preview(headers, [], [
        app(url="https://jobs.example.test/jobs/1"),              # 0: proposed
        app(url=""),                                                # 1: no URL, same identity
        app(url="https://jobs.example.test/jobs/1?utm_source=x"),  # 2: same canonical URL
    ])

    assert [row["application_index"] for row in result["proposed_rows"]] == [0]
    assert result["decisions"][1]["prior_application_indexes"] == [0]
    assert result["decisions"][2]["prior_application_indexes"] == [0]
    assert result["decisions"][2]["decision"] == "SUPPRESSED"
