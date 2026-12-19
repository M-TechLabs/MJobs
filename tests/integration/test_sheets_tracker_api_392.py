"""Mounted append-only Google Sheets tracker API and migration tests (#392)."""
from __future__ import annotations

import copy
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import inspect

from apps.api.main import create_app
from apps.api.sheets_tracker import create_sheets_tracker_router
from packages.persistence import models as m
from packages.persistence.store import Store


ROOT = Path(__file__).resolve().parents[2]
PROFILE = {
    "id": "fixture", "name": "Alex Fixture", "email": "alex@example.test",
    "facts": [], "answers": [],
}
OTHER_PROFILE = {
    "id": "other-profile", "name": "Other Synthetic",
    "email": "other@example.test", "facts": [], "answers": [],
}


def insert_application(store, profile_id="fixture", *, company="Example Co",
                       title="Analyst", url="https://jobs.example.test/jobs/1",
                       suffix="1", created_at="2026-12-15T10:00:00+00:00"):
    version = store.profile(profile_id)["version"]
    company_id = f"company-{profile_id}-{suffix}"
    job_id = f"job-{profile_id}-{suffix}"
    route_id = f"route-{profile_id}-{suffix}"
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
            id=f"application-{profile_id}-{suffix}", job_id=job_id,
            route_id=route_id, profile_id=profile_id,
            profile_version=version, state="PREPARED", target="MOCK",
            fact_ids=[], trace={}, document_version=1,
            created_at=created_at, submitted_at=None,
        ))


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

    def read_snapshot(self):
        self.read_calls += 1
        return {
            "headers": list(self.headers),
            "rows": [list(row) for row in self.rows],
        }

    def append_rows(self, rows):
        self.append_calls.append([list(row) for row in rows])
        self.rows.extend([list(row) for row in rows])
        return {"appended_row_count": len(rows)}

    def update_rows(self, *args, **kwargs):
        self.update_calls.append((args, kwargs))
        raise AssertionError("External updates are never allowed")

    def delete_rows(self, *args, **kwargs):
        self.delete_calls.append((args, kwargs))
        raise AssertionError("External deletes are never allowed")


@pytest.fixture
def env(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'sheet-api.db').as_posix()}")
    store.migrate()
    store.save_profile(copy.deepcopy(PROFILE))
    store.save_profile(copy.deepcopy(OTHER_PROFILE))
    transport = FakeAppendOnlyTransport()
    app = FastAPI()
    app.include_router(create_sheets_tracker_router(store, transport=transport))
    client = TestClient(app)
    yield store, transport, client, app
    client.close()
    store.engine.dispose()


def test_router_append_only_flow_negative_controls_and_profile_isolation(env):
    store, transport, client, _app = env
    insert_application(store, suffix="one", company="Owner Co",
                       title="Owner Role", url="https://jobs.example.test/owner/1")
    insert_application(store, "other-profile", suffix="two", company="Other Co",
                       title="Other Role", url="https://jobs.example.test/other/2")
    owner = "/profiles/fixture/sheets-tracker"
    other = "/profiles/other-profile/sheets-tracker"
    private_note = "SYNTHETIC_EXTERNAL_PRIVATE_NOTE"
    transport.headers = ["Private Notes", "Company", "Title", "Application URL", "Status"]
    transport.rows = [[private_note, "Owner Co", "Owner Role",
                       "https://jobs.example.test/owner/1", "APPLIED"]]
    existing_before = copy.deepcopy(transport.rows)
    secret = "SYNTHETIC_GOOGLE_ACCESS_TOKEN"

    default = client.get(f"{owner}/target")
    assert default.status_code == 200, default.text
    assert default.json() == {
        "profile_id": "fixture", "configured": False, "enabled": False,
        "spreadsheet_id": None, "sheet_name": None, "updated_at": None,
    }
    assert transport.read_calls == 0
    assert transport.append_calls == []

    secret_body = {
        "enabled": True, "spreadsheet_id": "owner-sheet",
        "sheet_name": "Tracker", "access_token": secret,
    }
    rejected = client.put(f"{owner}/target", json=secret_body)
    assert rejected.status_code == 422
    assert rejected.json() == {"detail": {"code": "SHEETS_TRACKER_INVALID_TARGET"}}
    assert secret not in rejected.text
    assert secret not in client.get(f"{owner}/target").text
    assert transport.read_calls == 0
    assert transport.append_calls == []

    saved = client.put(f"{owner}/target", json={
        "enabled": True, "spreadsheet_id": "owner-sheet", "sheet_name": "Tracker",
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["enabled"] is True
    assert saved.json()["spreadsheet_id"] == "owner-sheet"
    assert saved.headers["cache-control"] == "no-store"
    assert transport.read_calls == 0
    assert transport.append_calls == []

    foreign_header = client.get(
        f"{owner}/target", headers={"X-Profile-ID": "other-profile"},
    )
    assert foreign_header.status_code == 404
    assert foreign_header.json() == {
        "detail": {"code": "SHEETS_TRACKER_PROFILE_NOT_FOUND"},
    }
    assert "owner-sheet" not in foreign_header.text
    assert transport.read_calls == 0

    plan_response = client.post(f"{owner}/plan", json={
        "headers": transport.headers, "rows": transport.rows,
    })
    assert plan_response.status_code == 200, plan_response.text
    plan = plan_response.json()
    assert plan["preview_only"] is True
    assert plan["append_only"] is True
    assert plan["proposed_row_count"] == 0
    assert plan["matched_count"] == 1
    assert private_note not in plan_response.text
    assert secret not in plan_response.text
    assert transport.read_calls == 0
    assert transport.append_calls == []

    # Invalid snapshot preview fails closed with no transport calls.
    invalid = client.post(f"{owner}/plan", json={"headers": [], "rows": [["bad"]]})
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": {"code": "PREVIEW_INVALID_SNAPSHOT"}}
    assert transport.read_calls == 0
    assert transport.append_calls == []

    # Preview on an empty sheet proposes the new owner row plus default header creation.
    empty_plan_response = client.post(f"{owner}/plan", json={"headers": [], "rows": []})
    assert empty_plan_response.status_code == 200, empty_plan_response.text
    empty_plan = empty_plan_response.json()
    assert empty_plan["proposed_row_count"] == 1
    assert empty_plan["will_append_header_row"] is True
    assert empty_plan["rows_to_append_count"] == 2
    assert empty_plan["default_headers"] == [
        "Company", "Title", "Application URL", "Status", "Created At", "Submitted At",
    ]
    assert other not in empty_plan_response.text
    assert "Other Co" not in empty_plan_response.text
    assert transport.read_calls == 0

    # Confirm no-op sync against the existing sheet plan: zero new rows, zero writes.
    matched_plan = client.post(f"{owner}/plan", json={
        "headers": transport.headers, "rows": transport.rows,
    }).json()
    no_op = client.post(f"{owner}/sync", json={
        "confirmed": True, "expected_plan_sha256": matched_plan["plan_sha256"],
    })
    assert no_op.status_code == 200, no_op.text
    assert no_op.json()["appended_row_count"] == 0
    assert no_op.json()["already_in_sync"] is True
    assert private_note not in no_op.text
    assert transport.read_calls == 1
    assert transport.append_calls == []
    assert transport.rows == existing_before

    # Add a new application and confirm a real append onto the non-empty sheet.
    insert_application(store, suffix="new", company="New Co",
                       title="New Role", url="https://jobs.example.test/new/2",
                       created_at="2026-12-16T10:00:00+00:00")
    append_plan_response = client.post(f"{owner}/plan", json={
        "headers": transport.headers, "rows": transport.rows,
    })
    assert append_plan_response.status_code == 200, append_plan_response.text
    append_plan = append_plan_response.json()
    assert append_plan["proposed_row_count"] == 1
    assert append_plan["will_append_header_row"] is False
    assert append_plan["proposed_rows"][0]["cells"][:4] == [
        "", "New Co", "New Role", "https://jobs.example.test/new/2",
    ]
    appended = client.post(f"{owner}/sync", json={
        "confirmed": True, "expected_plan_sha256": append_plan["plan_sha256"],
    })
    assert appended.status_code == 200, appended.text
    receipt = appended.json()
    assert receipt["mode"] == "APPEND_ONLY"
    assert receipt["profile_id"] == "fixture"
    assert receipt["confirmed"] is True
    assert receipt["appended_row_count"] == 1
    assert receipt["header_row_appended"] is False
    assert receipt["external_rows_modified"] == 0
    assert receipt["external_rows_deleted"] == 0
    assert receipt["mjobs_source_of_truth"] is True
    assert receipt["target"] == {"spreadsheet_id": "owner-sheet", "sheet_name": "Tracker"}
    assert transport.read_calls == 2
    assert len(transport.append_calls) == 1
    assert transport.append_calls[0] == [[
        "", "New Co", "New Role", "https://jobs.example.test/new/2", "PREPARED",
    ]]
    assert transport.update_calls == []
    assert transport.delete_calls == []
    assert transport.rows[0] == existing_before[0]
    assert len(transport.rows) == 2
    assert private_note not in appended.text
    assert secret not in appended.text
    assert transport.secret not in appended.text

    # Repeated plan/sync now appends nothing; the old digest is stale and rejected.
    repeat_plan = client.post(f"{owner}/plan", json={
        "headers": transport.headers, "rows": transport.rows,
    }).json()
    assert repeat_plan["proposed_row_count"] == 0
    repeated = client.post(f"{owner}/sync", json={
        "confirmed": True, "expected_plan_sha256": repeat_plan["plan_sha256"],
    })
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["appended_row_count"] == 0
    assert len(transport.append_calls) == 1
    stale = client.post(f"{owner}/sync", json={
        "confirmed": True, "expected_plan_sha256": append_plan["plan_sha256"],
    })
    assert stale.status_code == 409
    assert stale.json() == {"detail": {"code": "SHEETS_TRACKER_PLAN_STALE"}}
    assert len(transport.append_calls) == 1
    assert len(transport.rows) == 2

    # Unconfirmed and malformed sync requests never touch the transport.
    unconfirmed = client.post(f"{owner}/sync", json={
        "confirmed": False, "expected_plan_sha256": append_plan["plan_sha256"],
    })
    assert unconfirmed.status_code == 422
    assert unconfirmed.json() == {
        "detail": {"code": "SHEETS_TRACKER_CONFIRMATION_REQUIRED"},
    }
    reads_before_rejections = transport.read_calls

    extra_sync = client.post(f"{owner}/sync", json={
        "confirmed": True, "expected_plan_sha256": append_plan["plan_sha256"],
        "access_token": secret,
    })
    assert extra_sync.status_code == 422
    assert extra_sync.json() == {"detail": {"code": "SHEETS_TRACKER_INVALID_REQUEST"}}
    assert secret not in extra_sync.text
    assert transport.read_calls == reads_before_rejections

    # Foreign profile remains independent: no target, no owner rows, and failed target gate.
    other_target = client.get(f"{other}/target")
    assert other_target.status_code == 200
    assert other_target.json()["configured"] is False
    assert "owner-sheet" not in other_target.text
    reads_before = transport.read_calls
    other_plan = client.post(f"{other}/plan", json={"headers": [], "rows": []})
    assert other_plan.status_code == 409
    assert other_plan.json() == {"detail": {"code": "SHEETS_TRACKER_TARGET_DISABLED"}}
    other_sync = client.post(f"{other}/sync", json={
        "confirmed": True, "expected_plan_sha256": append_plan["plan_sha256"],
    })
    assert other_sync.status_code == 409
    assert transport.read_calls == reads_before
    assert len(transport.append_calls) == 1

    # Other profile can configure and sync an empty sheet only for its own row.
    other_saved = client.put(f"{other}/target", json={
        "enabled": True, "spreadsheet_id": "other-sheet", "sheet_name": "OtherTracker",
    })
    assert other_saved.status_code == 200, other_saved.text
    transport.headers = []
    transport.rows = []
    other_plan = client.post(f"{other}/plan", json={"headers": [], "rows": []})
    assert other_plan.status_code == 200, other_plan.text
    other_payload = other_plan.json()
    assert other_payload["profile_id"] == "other-profile"
    assert other_payload["proposed_row_count"] == 1
    assert other_payload["will_append_header_row"] is True
    assert other_payload["proposed_rows"][0]["cells"][:2] == ["Other Co", "Other Role"]
    assert "Owner Co" not in other_plan.text
    other_receipt = client.post(f"{other}/sync", json={
        "confirmed": True, "expected_plan_sha256": other_payload["plan_sha256"],
    })
    assert other_receipt.status_code == 200, other_receipt.text
    assert other_receipt.json()["profile_id"] == "other-profile"
    assert other_receipt.json()["target"] == {
        "spreadsheet_id": "other-sheet", "sheet_name": "OtherTracker",
    }
    assert other_receipt.json()["header_row_appended"] is True
    assert other_receipt.json()["appended_row_count"] == 2
    assert transport.rows[0] == [
        "Company", "Title", "Application URL", "Status", "Created At", "Submitted At",
    ]
    assert transport.rows[1][:2] == ["Other Co", "Other Role"]
    assert "Owner Co" not in repr(transport.rows)

    missing = client.get("/profiles/not-a-profile/sheets-tracker/target")
    assert missing.status_code == 404
    assert missing.json() == {"detail": {"code": "SHEETS_TRACKER_PROFILE_NOT_FOUND"}}
    assert transport.update_calls == []
    assert transport.delete_calls == []


def test_router_without_transport_fails_closed_and_body_bounds(env):
    store, transport, _client, _app = env
    insert_application(store, suffix="one")
    app = FastAPI()
    app.include_router(create_sheets_tracker_router(store))
    client = TestClient(app)
    try:
        owner = "/profiles/fixture/sheets-tracker"
        assert client.put(f"{owner}/target", json={
            "enabled": True, "spreadsheet_id": "owner-sheet", "sheet_name": "Tracker",
        }).status_code == 200
        plan = client.post(f"{owner}/plan", json={"headers": [], "rows": []})
        assert plan.status_code == 200, plan.text
        digest = plan.json()["plan_sha256"]
        unavailable = client.post(f"{owner}/sync", json={
            "confirmed": True, "expected_plan_sha256": digest,
        })
        assert unavailable.status_code == 503
        assert unavailable.json() == {
            "detail": {"code": "SHEETS_TRACKER_TRANSPORT_UNAVAILABLE"},
        }
        assert transport.read_calls == 0
        assert transport.append_calls == []

        oversized = client.put(
            f"{owner}/target",
            content=b'{"headers": "' + b"x" * 20_000 + b'"}',
            headers={"Content-Type": "application/json"},
        )
        assert oversized.status_code == 413
        assert oversized.json() == {"detail": {"code": "SHEETS_TRACKER_BODY_TOO_LARGE"}}
        wrong_type = client.post(
            f"{owner}/plan", content="not-json",
            headers={"Content-Type": "text/plain"},
        )
        assert wrong_type.status_code == 415
        assert wrong_type.json() == {"detail": {"code": "SHEETS_TRACKER_JSON_REQUIRED"}}
        bad_json = client.post(
            f"{owner}/plan", content=b"{",
            headers={"Content-Type": "application/json"},
        )
        assert bad_json.status_code == 400
        assert bad_json.json() == {"detail": {"code": "SHEETS_TRACKER_INVALID_BODY"}}
    finally:
        client.close()


def test_main_app_mounts_sheets_tracker_with_no_default_transport(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'main.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    store = Store(url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(copy.deepcopy(PROFILE))
    insert_application(store, suffix="one")
    app = create_app(store, "http://127.0.0.1:1", tmp_path, operation_mode="FIXTURE")
    with TestClient(app) as client:
        path = "/profiles/fixture/sheets-tracker"
        assert client.get(f"{path}/target").status_code == 200
        assert client.put(f"{path}/target", json={
            "enabled": True, "spreadsheet_id": "main-sheet", "sheet_name": "Tracker",
        }).status_code == 200
        plan = client.post(f"{path}/plan", json={"headers": [], "rows": []})
        assert plan.status_code == 200, plan.text
        response = client.post(f"{path}/sync", json={
            "confirmed": True, "expected_plan_sha256": plan.json()["plan_sha256"],
        })
        assert response.status_code == 503
        assert response.json() == {
            "detail": {"code": "SHEETS_TRACKER_TRANSPORT_UNAVAILABLE"},
        }
    store.engine.dispose()


def test_versioned_migration_graph_upgrade_and_downgrade_protection(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'migration.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    scripts = ScriptDirectory.from_config(config)
    heads = scripts.get_heads()
    assert len(heads) == 1, f"expected one Alembic head, found {heads}"
    assert scripts.get_revision("20261218st01").down_revision == "20261216fs01"
    ancestors = set()
    pending = [heads[0]]
    while pending:
        revision = pending.pop()
        if revision is not None and revision not in ancestors:
            ancestors.add(revision)
            parents = scripts.get_revision(revision).down_revision
            pending.extend((parents,) if isinstance(parents, str) else parents or ())
    assert "20261218st01" in ancestors
    command.upgrade(config, "20261216fs01")
    store = Store(url)
    try:
        assert "sheets_tracker_targets" not in inspect(store.engine).get_table_names()
        store.save_profile(copy.deepcopy(PROFILE))
        command.upgrade(config, "20261218st01")
        assert "sheets_tracker_targets" in inspect(store.engine).get_table_names()
        saved = client_save_target(store)
        assert saved["enabled"] is True
        with pytest.raises(RuntimeError, match="Refusing to discard Google Sheets tracker targets"):
            command.downgrade(config, "20261216fs01")
        with store.engine.begin() as connection:
            connection.execute(m.sheets_tracker_targets.delete())
        command.downgrade(config, "20261216fs01")
        assert "sheets_tracker_targets" not in inspect(store.engine).get_table_names()
        assert store.profile("fixture")["id"] == "fixture"
    finally:
        store.engine.dispose()


def client_save_target(store):
    from services.sheets_tracker_sync import save_sheets_tracker_target
    return save_sheets_tracker_target(store, "fixture", {
        "enabled": True, "spreadsheet_id": "owner-sheet", "sheet_name": "Tracker",
    })
