"""Append-only Google Sheets tracker sync service tests (MJ-REF-022 #392)."""
from __future__ import annotations

import copy
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from packages.persistence import models as m
from packages.persistence.store import Store
from services.sheets_tracker_sync import (
    DEFAULT_SHEET_NAME,
    SheetsTrackerSyncError,
    build_sheets_tracker_sync_plan,
    execute_sheets_tracker_sync,
    plan_sheets_tracker_sync,
    read_sheets_tracker_target,
    save_sheets_tracker_target,
)


PROFILE = {
    "id": "fixture",
    "name": "Alex Fixture",
    "email": "alex@example.test",
    "facts": [],
    "answers": [],
}
OTHER_PROFILE = {
    "id": "other-profile",
    "name": "Other Synthetic",
    "email": "other@example.test",
    "facts": [],
    "answers": [],
}


def app(company="Example Co", title="Analyst", url="https://jobs.example.test/jobs/1",
        state="PREPARED", created_at="2026-12-15T10:00:00+00:00",
        submitted_at=None):
    return {
        "company": company,
        "title": title,
        "application_url": url,
        "state": state,
        "created_at": created_at,
        "submitted_at": submitted_at,
        "target": "PRIVATE_TARGET",
        "provider": "PRIVATE_PROVIDER",
    }


@pytest.fixture
def store(tmp_path):
    instance = Store(f"sqlite:///{(tmp_path / 'sync.db').as_posix()}")
    instance.migrate()
    instance.save_profile(copy.deepcopy(PROFILE))
    instance.save_profile(copy.deepcopy(OTHER_PROFILE))
    yield instance
    instance.engine.dispose()


def insert_application(store, profile_id="fixture", *, company="Example Co",
                       title="Analyst", url="https://jobs.example.test/jobs/1",
                       state="PREPARED", created_at="2026-12-15T10:00:00+00:00",
                       submitted_at=None, suffix=None):
    suffix = suffix or url.rsplit("/", 1)[-1]
    company_id = f"company-{profile_id}-{suffix}"
    job_id = f"job-{profile_id}-{suffix}"
    route_id = f"route-{profile_id}-{suffix}"
    application_id = f"application-{profile_id}-{suffix}"
    version = store.profile(profile_id)["version"]
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert().values(
            id=company_id, name=company, domain="example.test",
        ))
        connection.execute(m.jobs.insert().values(
            id=job_id, company_id=company_id, requisition=f"REQ-{suffix}",
            title=title, description="Synthetic role.", skills=[],
            location="Remote", remote_type="REMOTE", attributes={},
        ))
        connection.execute(m.routes.insert().values(
            id=route_id, job_id=job_id, company_id=company_id,
            provider="synthetic", tenant="synthetic",
            requisition=f"REQ-{suffix}", url=url,
        ))
        connection.execute(m.applications.insert().values(
            id=application_id, job_id=job_id, route_id=route_id,
            profile_id=profile_id, profile_version=version, state=state,
            target="MOCK", fact_ids=[], trace={}, document_version=1,
            created_at=created_at, submitted_at=submitted_at,
        ))
    return application_id


def enable_target(store, profile_id="fixture", *, enabled=True,
                  spreadsheet_id="sheet-tracker-alpha-1",
                  sheet_name="Tracker"):
    return save_sheets_tracker_target(store, profile_id, {
        "enabled": enabled,
        "spreadsheet_id": spreadsheet_id,
        "sheet_name": sheet_name,
    })


class FakeAppendOnlyTransport:
    append_only = True

    def __init__(self, headers=None, rows=None):
        self.headers = list(headers or [])
        self.rows = [list(row) for row in (rows or [])]
        self.read_calls = 0
        self.append_calls = []
        self.update_calls = []
        self.delete_calls = []
        self.secret = "SYNTHETIC_TRANSPORT_SECRET"
        self.fail_read = False
        self.fail_append = False
        self.snapshot_override = None
        self.append_result_override = None

    def read_snapshot(self):
        self.read_calls += 1
        if self.fail_read:
            raise RuntimeError(f"read failed with {self.secret}")
        if self.snapshot_override is not None:
            return self.snapshot_override
        return {
            "headers": list(self.headers),
            "rows": [list(row) for row in self.rows],
        }

    def append_rows(self, rows):
        self.append_calls.append([list(row) for row in rows])
        if self.fail_append:
            raise RuntimeError(f"append failed with {self.secret}")
        if self.append_result_override is not None:
            return self.append_result_override
        self.rows.extend([list(row) for row in rows])
        return {"appended_row_count": len(rows)}

    def update_rows(self, *args, **kwargs):
        self.update_calls.append((args, kwargs))
        raise AssertionError("External updates are never allowed")

    def delete_rows(self, *args, **kwargs):
        self.delete_calls.append((args, kwargs))
        raise AssertionError("External deletes are never allowed")


def test_plan_reuses_compare_first_matching_and_holds_ambiguous_rows():
    applications = [
        app(company="Matched Co", title="First", url="https://jobs.example.test/a/1"),
        app(company="Fallback Co", title="Fallback Role", url="https://jobs.example.test/b/2"),
        app(company="Ambiguous Co", title="Same Title", url="https://jobs.example.test/c/3"),
        app(company="=New Co", title="New Role", url="https://jobs.example.test/d/4"),
    ]
    headers = ["Company", "Title", "Application URL", "Private Notes", "Status"]
    existing_cells = "SYNTHETIC_EXTERNAL_PRIVATE_NOTE"
    rows = [
        ["Matched Co", "Old Title", "https://JOBS.example.test/a/1/?utm_source=mail", existing_cells, "OLD"],
        ["Fallback Co", "fallback role", "", "SECOND_PRIVATE_NOTE", "OLD"],
        ["Ambiguous Co", "Same Title", "", "THIRD_PRIVATE_NOTE", "OLD"],
        ["ambiguous co", "same title", "", "FOURTH_PRIVATE_NOTE", "OLD"],
    ]

    plan = build_sheets_tracker_sync_plan(
        applications, headers, rows,
        profile_id="fixture",
        target={"configured": True, "enabled": True,
                "spreadsheet_id": "sheet-1", "sheet_name": "Tracker"},
    )

    assert plan["preview_only"] is True
    assert plan["append_only"] is True
    assert len(plan["plan_sha256"]) == 64
    assert plan["header_mapping"] == {
        "company": 0, "title": 1, "application_url": 2,
        "state": 4, "created_at": None, "submitted_at": None,
    }
    assert plan["matched_count"] == 2
    assert plan["held_rows"] == [{
        "application_index": 2, "decision": "HELD",
        "reason": "AMBIGUOUS_COMPANY_TITLE", "existing_row_indexes": [2, 3],
    }]
    assert [row["application_index"] for row in plan["proposed_rows"]] == [3]
    assert plan["proposed_rows"][0]["cells"] == [
        "'=New Co", "New Role", "https://jobs.example.test/d/4", "",
        "PREPARED",
    ]
    assert plan["default_headers"] is None
    assert plan["will_append_header_row"] is False
    assert plan["rows_to_append_count"] == 1
    serialized = repr(plan)
    assert existing_cells not in serialized
    assert "SECOND_PRIVATE_NOTE" not in serialized
    assert "PRIVATE_TARGET" not in serialized
    assert "PRIVATE_PROVIDER" not in serialized


def test_plan_empty_sheet_creates_safe_default_headers_and_is_stable():
    plan = build_sheets_tracker_sync_plan(
        [app(company="=Example Co")], [], [],
        profile_id="fixture",
        target={"configured": True, "enabled": True,
                "spreadsheet_id": "sheet-1", "sheet_name": "Tracker"},
    )
    assert plan["default_headers"] == [
        "Company", "Title", "Application URL", "Status", "Created At", "Submitted At",
    ]
    assert plan["will_append_header_row"] is True
    assert plan["rows_to_append_count"] == 2
    assert plan["proposed_rows"][0]["cells"][0] == "'=Example Co"
    # No applications means no header creation either.
    empty = build_sheets_tracker_sync_plan(
        [], [], [],
        profile_id="fixture",
        target={"configured": True, "enabled": True,
                "spreadsheet_id": "sheet-1", "sheet_name": "Tracker"},
    )
    assert empty["proposed_row_count"] == 0
    assert empty["will_append_header_row"] is False
    assert empty["rows_to_append_count"] == 0


def test_plan_invalid_snapshot_fails_closed():
    with pytest.raises(SheetsTrackerSyncError) as error:
        build_sheets_tracker_sync_plan([app()], [], [["data"]])
    assert error.value.code == "PREVIEW_INVALID_SNAPSHOT"
    with pytest.raises(SheetsTrackerSyncError) as error:
        build_sheets_tracker_sync_plan([app()], ["Company"] * 65, [])
    assert error.value.code == "PREVIEW_TOO_LARGE"


def test_target_defaults_disabled_and_persists_only_non_secret_settings(store, tmp_path):
    initial = read_sheets_tracker_target(store, "fixture")
    assert initial == {
        "profile_id": "fixture", "configured": False, "enabled": False,
        "spreadsheet_id": None, "sheet_name": None, "updated_at": None,
    }
    with pytest.raises(SheetsTrackerSyncError) as error:
        plan_sheets_tracker_sync(store, "fixture", [], [])
    assert error.value.code == "TARGET_DISABLED"

    saved = enable_target(store)
    assert saved["configured"] is True
    assert saved["enabled"] is True
    assert saved["spreadsheet_id"] == "sheet-tracker-alpha-1"
    assert saved["sheet_name"] == "Tracker"

    reopened = Store(store.url)
    try:
        persisted = read_sheets_tracker_target(reopened, "fixture")
    finally:
        reopened.engine.dispose()
    assert persisted["enabled"] is True
    assert persisted["sheet_name"] == "Tracker"

    secret = "SYNTHETIC_SHEETS_ACCESS_TOKEN"
    for invalid in (
        {"enabled": True, "spreadsheet_id": "sheet-1", "sheet_name": "Tracker",
         "access_token": secret},
        {"enabled": "yes", "spreadsheet_id": "sheet-1", "sheet_name": "Tracker"},
        {"enabled": True, "spreadsheet_id": "https://docs.google.com?token=" + secret,
         "sheet_name": "Tracker"},
        {"enabled": True, "spreadsheet_id": "sheet-1", "sheet_name": "Bad\nName"},
    ):
        with pytest.raises(SheetsTrackerSyncError) as error:
            save_sheets_tracker_target(store, "fixture", invalid)
        assert error.value.code == "INVALID_TARGET"
        assert secret not in repr(error.value)
    with store.engine.connect() as connection:
        row = connection.execute(m.sheets_tracker_targets.select()).mappings().one()
    assert secret not in repr(row)
    assert row["spreadsheet_id"] == "sheet-tracker-alpha-1"

    disabled = enable_target(store, enabled=False)
    assert disabled["enabled"] is False
    with pytest.raises(SheetsTrackerSyncError) as error:
        plan_sheets_tracker_sync(store, "fixture", [], [])
    assert error.value.code == "TARGET_DISABLED"


def test_execute_requires_explicit_confirmation_plan_and_append_only_transport(store):
    insert_application(store)
    enable_target(store)
    transport = FakeAppendOnlyTransport()
    valid_digest = "a" * 64

    for confirmed in (False, "true", 1, None):
        with pytest.raises(SheetsTrackerSyncError) as error:
            execute_sheets_tracker_sync(
                store, "fixture", transport, confirmed=confirmed,
                expected_plan_sha256=valid_digest,
            )
        assert error.value.code == "CONFIRMATION_REQUIRED"
    assert transport.read_calls == 0
    assert transport.append_calls == []

    for digest in (None, "", "A" * 64, "abc", ["a" * 64]):
        with pytest.raises(SheetsTrackerSyncError) as error:
            execute_sheets_tracker_sync(
                store, "fixture", transport, confirmed=True,
                expected_plan_sha256=digest,
            )
        assert error.value.code == "PLAN_REQUIRED"
    assert transport.read_calls == 0

    not_append_only = FakeAppendOnlyTransport()
    not_append_only.append_only = False
    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", not_append_only, confirmed=True,
            expected_plan_sha256=valid_digest,
        )
    assert error.value.code == "TRANSPORT_NOT_APPEND_ONLY"
    assert not_append_only.read_calls == 0

    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", None, confirmed=True,
            expected_plan_sha256=valid_digest,
        )
    assert error.value.code == "TRANSPORT_UNAVAILABLE"

    enable_target(store, enabled=False)
    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", transport, confirmed=True,
            expected_plan_sha256=valid_digest,
        )
    assert error.value.code == "TARGET_DISABLED"
    assert transport.read_calls == 0
    assert transport.append_calls == []


def test_execute_never_writes_when_transport_read_or_preview_fails(store):
    insert_application(store)
    enable_target(store)
    digest = "b" * 64

    failing_read = FakeAppendOnlyTransport()
    failing_read.fail_read = True
    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", failing_read, confirmed=True,
            expected_plan_sha256=digest,
        )
    assert error.value.code == "TRANSPORT_READ_FAILED"
    assert failing_read.read_calls == 1
    assert failing_read.append_calls == []
    assert "SYNTHETIC_TRANSPORT_SECRET" not in str(error.value)

    invalid_snapshot = FakeAppendOnlyTransport()
    invalid_snapshot.snapshot_override = {"headers": [], "rows": "not-a-list"}
    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", invalid_snapshot, confirmed=True,
            expected_plan_sha256=digest,
        )
    assert error.value.code == "TRANSPORT_SNAPSHOT_INVALID"
    assert invalid_snapshot.append_calls == []

    preview_failure = FakeAppendOnlyTransport(headers=["Company"], rows=[["only-one-column"], ["x", "too-many"]])
    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", preview_failure, confirmed=True,
            expected_plan_sha256=digest,
        )
    assert error.value.code == "PREVIEW_INVALID_SNAPSHOT"
    assert preview_failure.append_calls == []

    bad_append = FakeAppendOnlyTransport()
    ready = plan_sheets_tracker_sync(store, "fixture", bad_append.headers, bad_append.rows)
    bad_append.fail_append = True
    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", bad_append, confirmed=True,
            expected_plan_sha256=ready["plan_sha256"],
        )
    assert error.value.code == "TRANSPORT_APPEND_FAILED"
    assert "SYNTHETIC_TRANSPORT_SECRET" not in str(error.value)

    unconfirmed = FakeAppendOnlyTransport()
    unconfirmed.append_result_override = {"appended_row_count": 99}
    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", unconfirmed, confirmed=True,
            expected_plan_sha256=ready["plan_sha256"],
        )
    assert error.value.code == "TRANSPORT_APPEND_UNCONFIRMED"


def test_execute_rejects_stale_plan_without_any_external_write(store):
    insert_application(store)
    enable_target(store)
    preview_transport = FakeAppendOnlyTransport(headers=["Company", "Title", "Application URL"])
    ready = plan_sheets_tracker_sync(
        store, "fixture", preview_transport.headers, preview_transport.rows,
    )
    changed = FakeAppendOnlyTransport(
        headers=["Company", "Title", "Application URL"],
        rows=[["Other", "Role", "https://jobs.example.test/existing"]],
    )
    before = copy.deepcopy(changed.rows)
    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", changed, confirmed=True,
            expected_plan_sha256=ready["plan_sha256"],
        )
    assert error.value.code == "PLAN_STALE"
    assert changed.read_calls == 1
    assert changed.append_calls == []
    assert changed.rows == before


def test_execute_appends_only_new_rows_idempotently_and_never_edits_external_rows(store):
    insert_application(store, suffix="a", company="Matched Co", title="First",
                       url="https://jobs.example.test/a/1")
    insert_application(store, suffix="b", company="New Co", title="Second",
                       url="https://jobs.example.test/b/2",
                       created_at="2026-12-16T10:00:00+00:00")
    enable_target(store)
    private_note = "SYNTHETIC_EXTERNAL_PRIVATE_NOTE"
    transport = FakeAppendOnlyTransport(
        headers=["Private Notes", "Company", "Title", "Application URL", "Status"],
        rows=[[private_note, "Matched Co", "First",
               "https://jobs.example.test/a/1?utm_source=x", "APPLIED"]],
    )
    existing_rows_before = copy.deepcopy(transport.rows)
    ready = plan_sheets_tracker_sync(store, "fixture", transport.headers, transport.rows)
    assert ready["proposed_row_count"] == 1
    assert ready["held_rows"] == []

    receipt = execute_sheets_tracker_sync(
        store, "fixture", transport, confirmed=True,
        expected_plan_sha256=ready["plan_sha256"],
    )

    assert transport.read_calls == 1
    assert len(transport.append_calls) == 1
    assert transport.append_calls[0] == [[
        "", "New Co", "Second", "https://jobs.example.test/b/2", "PREPARED",
    ]]
    assert transport.rows[:1] == existing_rows_before
    assert len(transport.rows) == 2
    assert transport.update_calls == []
    assert transport.delete_calls == []
    assert receipt["mode"] == "APPEND_ONLY"
    assert receipt["confirmed"] is True
    assert receipt["appended_row_count"] == 1
    assert receipt["header_row_appended"] is False
    assert receipt["external_rows_modified"] == 0
    assert receipt["external_rows_deleted"] == 0
    assert receipt["mjobs_source_of_truth"] is True
    assert receipt["held_count"] == 0
    assert receipt["plan_sha256"] == ready["plan_sha256"]
    assert private_note not in repr(receipt)
    assert transport.secret not in repr(receipt)

    # A repeated sync re-reads the sheet, finds both applications present, and appends nothing.
    repeated_plan = plan_sheets_tracker_sync(
        store, "fixture", transport.headers, transport.rows,
    )
    assert repeated_plan["proposed_row_count"] == 0
    assert repeated_plan["matched_count"] == 2
    repeated_receipt = execute_sheets_tracker_sync(
        store, "fixture", transport, confirmed=True,
        expected_plan_sha256=repeated_plan["plan_sha256"],
    )
    assert repeated_receipt["appended_row_count"] == 0
    assert repeated_receipt["already_in_sync"] is True
    assert len(transport.append_calls) == 1
    assert len(transport.rows) == 2

    # Replaying the original plan digest now fails closed without duplicating rows.
    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", transport, confirmed=True,
            expected_plan_sha256=ready["plan_sha256"],
        )
    assert error.value.code == "PLAN_STALE"
    assert len(transport.append_calls) == 1
    assert len(transport.rows) == 2

    # An empty sheet appends safe default headers once, followed by the data row.
    insert_application(store, suffix="c", company="Empty Co", title="Third",
                       url="https://jobs.example.test/c/3",
                       created_at="2026-12-17T10:00:00+00:00")
    empty_transport = FakeAppendOnlyTransport()
    empty_plan = plan_sheets_tracker_sync(
        store, "fixture", empty_transport.headers, empty_transport.rows,
    )
    assert empty_plan["will_append_header_row"] is True
    assert empty_plan["rows_to_append_count"] == 4
    empty_receipt = execute_sheets_tracker_sync(
        store, "fixture", empty_transport, confirmed=True,
        expected_plan_sha256=empty_plan["plan_sha256"],
    )
    assert empty_receipt["header_row_appended"] is True
    assert empty_receipt["appended_row_count"] == 4
    assert empty_transport.append_calls[0][0] == [
        "Company", "Title", "Application URL", "Status", "Created At", "Submitted At",
    ]
    assert len(empty_transport.rows) == 4


def test_concurrent_confirmed_syncs_serialize_and_reject_the_second_plan(store):
    insert_application(store)
    enable_target(store)
    append_started = threading.Event()
    second_started = threading.Event()
    release_append = threading.Event()
    state_lock = threading.Lock()
    state = {"headers": [], "rows": [], "append_calls": 0, "read_calls": 0}

    class SharedTransport:
        append_only = True

        def read_snapshot(self):
            with state_lock:
                state["read_calls"] += 1
                return {
                    "headers": copy.deepcopy(state["headers"]),
                    "rows": copy.deepcopy(state["rows"]),
                }

        def append_rows(self, rows):
            append_started.set()
            assert release_append.wait(timeout=5)
            with state_lock:
                state["append_calls"] += 1
                appended = copy.deepcopy(rows)
                if not state["headers"] and appended:
                    state["headers"] = appended.pop(0)
                state["rows"].extend(appended)
            return {"appended_row_count": len(rows)}

    transport = SharedTransport()
    plan = plan_sheets_tracker_sync(store, "fixture", [], [])

    def execute():
        return execute_sheets_tracker_sync(
            store, "fixture", transport, confirmed=True,
            expected_plan_sha256=plan["plan_sha256"],
        )

    def execute_second():
        second_started.set()
        return execute()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(execute)
        assert append_started.wait(timeout=5)
        second = pool.submit(execute_second)
        assert second_started.wait(timeout=5)
        release_append.set()
        assert first.result(timeout=5)["appended_row_count"] == 2
        with pytest.raises(SheetsTrackerSyncError) as error:
            second.result(timeout=5)

    assert error.value.code == "PLAN_STALE"
    assert state["append_calls"] == 1
    assert len(state["rows"]) == 1


def test_sync_lock_is_released_after_transport_read_failure(store):
    insert_application(store)
    enable_target(store)
    transport = FakeAppendOnlyTransport()
    plan = plan_sheets_tracker_sync(store, "fixture", [], [])
    transport.fail_read = True

    with pytest.raises(SheetsTrackerSyncError) as error:
        execute_sheets_tracker_sync(
            store, "fixture", transport, confirmed=True,
            expected_plan_sha256=plan["plan_sha256"],
        )
    assert error.value.code == "TRANSPORT_READ_FAILED"

    transport.fail_read = False
    receipt = execute_sheets_tracker_sync(
        store, "fixture", transport, confirmed=True,
        expected_plan_sha256=plan["plan_sha256"],
    )
    assert receipt["appended_row_count"] == 2


def test_ambiguous_rows_are_held_and_never_appended(store):
    insert_application(store, suffix="amb", company="Ambiguous Co",
                       title="Same Title", url="https://jobs.example.test/amb/1")
    enable_target(store)
    transport = FakeAppendOnlyTransport(
        headers=["Company", "Title", "Application URL"],
        rows=[["Ambiguous Co", "Same Title", ""],
              ["ambiguous co", " same title ", ""]],
    )
    before = copy.deepcopy(transport.rows)
    plan = plan_sheets_tracker_sync(store, "fixture", transport.headers, transport.rows)
    assert plan["proposed_rows"] == []
    assert plan["held_rows"][0]["reason"] == "AMBIGUOUS_COMPANY_TITLE"
    assert plan["held_rows"][0]["existing_row_indexes"] == [0, 1]
    receipt = execute_sheets_tracker_sync(
        store, "fixture", transport, confirmed=True,
        expected_plan_sha256=plan["plan_sha256"],
    )
    assert receipt["appended_row_count"] == 0
    assert receipt["held_count"] == 1
    assert transport.append_calls == []
    assert transport.rows == before


def test_profile_isolation_and_foreign_profile_never_see_each_other(store):
    insert_application(store, "fixture", suffix="one", company="Owner Co",
                       title="Owner Role", url="https://jobs.example.test/owner/1")
    insert_application(store, "other-profile", suffix="two", company="Other Co",
                       title="Other Role", url="https://jobs.example.test/other/2")
    enable_target(store, "fixture", spreadsheet_id="owner-sheet")
    with pytest.raises(SheetsTrackerSyncError) as error:
        plan_sheets_tracker_sync(store, "other-profile", [], [])
    assert error.value.code == "TARGET_DISABLED"
    enable_target(store, "other-profile", spreadsheet_id="other-sheet")

    owner_transport = FakeAppendOnlyTransport()
    owner_plan = plan_sheets_tracker_sync(
        store, "fixture", owner_transport.headers, owner_transport.rows,
    )
    assert owner_plan["target"]["spreadsheet_id"] == "owner-sheet"
    assert owner_plan["proposed_row_count"] == 1
    assert owner_plan["proposed_rows"][0]["cells"][0] == "Owner Co"
    assert "Other Co" not in repr(owner_plan)
    assert "Owner Co" not in repr(plan_sheets_tracker_sync(
        store, "other-profile", owner_transport.headers, owner_transport.rows,
    ))

    receipt = execute_sheets_tracker_sync(
        store, "fixture", owner_transport, confirmed=True,
        expected_plan_sha256=owner_plan["plan_sha256"],
    )
    assert receipt["profile_id"] == "fixture"
    assert receipt["target"]["spreadsheet_id"] == "owner-sheet"
    assert owner_transport.rows[0] == [
        "Company", "Title", "Application URL", "Status", "Created At", "Submitted At",
    ]
    assert owner_transport.rows[1][:2] == ["Owner Co", "Owner Role"]
    assert "Other Co" not in repr(owner_transport.rows)


def test_profiles_and_store_instances_sharing_a_sheet_reject_stale_second_sync(store):
    insert_application(store, "fixture", suffix="shared-one", company="First Co",
                       title="First Role", url="https://jobs.example.test/shared/1")
    insert_application(store, "other-profile", suffix="shared-two", company="Second Co",
                       title="Second Role", url="https://jobs.example.test/shared/2")
    enable_target(store, "fixture", spreadsheet_id="shared-sheet")
    enable_target(store, "other-profile", spreadsheet_id="shared-sheet")
    headers = ["Company", "Title", "Application URL", "Status", "Created At", "Submitted At"]
    first_plan = plan_sheets_tracker_sync(store, "fixture", headers, [])
    second_plan = plan_sheets_tracker_sync(store, "other-profile", headers, [])
    transport = FakeAppendOnlyTransport(headers=headers)

    # A second Store object represents another app deployment using the same DB.
    other_deployment = Store(store.engine.url)
    try:
        first_receipt = execute_sheets_tracker_sync(
            store, "fixture", transport, confirmed=True,
            expected_plan_sha256=first_plan["plan_sha256"],
        )
        assert first_receipt["appended_row_count"] == 1
        with pytest.raises(SheetsTrackerSyncError) as error:
            execute_sheets_tracker_sync(
                other_deployment, "other-profile", transport, confirmed=True,
                expected_plan_sha256=second_plan["plan_sha256"],
            )
        assert error.value.code == "PLAN_STALE"
        assert len(transport.append_calls) == 1
        assert transport.rows[0][:2] == ["First Co", "First Role"]
        assert "Second Co" not in repr(transport.rows)
    finally:
        other_deployment.engine.dispose()
