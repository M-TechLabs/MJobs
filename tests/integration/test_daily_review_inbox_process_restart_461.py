"""Synthetic real-process restart regression for daily review inbox decisions (#461).

This fixture exercises the maintained FIXTURE-mode API route in two separate
headless Python processes against one temporary SQLite database.  The write
process creates the fixture and records REVIEWED and SNOOZED decisions; the
reopen process starts from the existing database and verifies the durable
decisions, idempotent replay, canonical job dedupe, and unchanged side-effect
tables without any listener, scheduler, provider, email, or network call.
"""

import json
import os
from pathlib import Path
import subprocess
import sys

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity
from apps.api.daily_review_inbox import read_review_decisions


ROOT = Path(__file__).resolve().parents[2]
DAY = "2026-12-14"
TIMEZONE = "America/Chicago"
AS_OF = "2026-12-14T20:00:00+00:00"
MATCH_AT = "2026-12-14T15:00:00+00:00"
SNOOZE_UNTIL = "2026-12-15T00:00:00+00:00"
JOB_ID = "process-restart-job"
REVIEWED_PROFILE = "process-restart-reviewed"
SNOOZED_PROFILE = "process-restart-snoozed"
EMPTY_PROFILE = "process-restart-empty"
REVIEW_REQUEST = "process-restart-review"
SNOOZE_REQUEST = "process-restart-snooze"
EXPECTED_CUTOFF_START = "2026-12-14T06:00:00+00:00"
EXPECTED_CUTOFF_END = "2026-12-14T20:00:00+00:00"


_CHILD_SCRIPT = r'''
import copy
import json
import os
import smtplib
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

(
    phase,
    database_url,
    output_dir,
    day,
    timezone_name,
    as_of_text,
    snooze_until,
    job_id,
    reviewed_profile,
    snoozed_profile,
    empty_profile,
    reviewed_request,
    snoozed_request,
    match_at,
) = sys.argv[1:15]

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from tests.integration.test_spine import PROFILE


NOW = datetime.fromisoformat(as_of_text)
EXPECTED_CUTOFF_START = "2026-12-14T06:00:00+00:00"
EXPECTED_CUTOFF_END = "2026-12-14T20:00:00+00:00"
MOCK_ORIGIN = "http://127.0.0.1:1"


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


def _rows(store, table, *, where=None):
    with store.engine.connect() as connection:
        statement = select(table)
        if where is not None:
            statement = statement.where(where)
        order = list(table.primary_key.columns) or list(table.columns)
        return [
            dict(row)
            for row in connection.execute(statement.order_by(*order)).mappings()
        ]


def _business_state(store):
    return {
        "profiles": _rows(store, m.profiles),
        "profile_versions": _rows(store, m.profile_versions),
        "facts": _rows(store, m.facts),
        "companies": _rows(store, m.companies),
        "jobs": _rows(store, m.jobs),
        "routes": _rows(store, m.routes),
        "postings": _rows(store, m.postings),
        "matches": _rows(store, m.matches),
        "applications": _rows(store, m.applications),
        "operations": _rows(store, m.operations),
        "documents": _rows(store, m.documents),
        "attempts": _rows(store, m.attempts),
        "non_decision_audit": _rows(
            store, m.audit, where=(m.audit.c.action != "DAILY_REVIEW_DECISION"),
        ),
    }


def _decision_events(store):
    return _rows(
        store, m.audit, where=(m.audit.c.action == "DAILY_REVIEW_DECISION"),
    )


def _seed_fixture(store):
    for profile_id, name in (
        (reviewed_profile, "Process Restart Reviewed"),
        (snoozed_profile, "Process Restart Snoozed"),
        (empty_profile, "Process Restart Empty"),
    ):
        profile = copy.deepcopy(PROFILE)
        profile.update({
            "id": profile_id,
            "name": name,
            "email": f"{profile_id}@example.invalid",
        })
        store.save_profile(profile)
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert(), {
            "id": "process-restart-company",
            "name": "Fixture Process Employer",
            "domain": "example.invalid",
            "parent_company_id": None,
            "relationship_type": None,
        })
        connection.execute(m.jobs.insert(), {
            "id": job_id,
            "company_id": "process-restart-company",
            "requisition": "process-restart-req-1",
            "title": "Synthetic Process Restart Role",
            "description": "Synthetic process restart role description.",
            "skills": ["Python"],
            "location": "Remote",
            "remote_type": "REMOTE",
            "attributes": {},
        })
        connection.execute(m.routes.insert(), [
            {
                "id": "process-restart-route-primary",
                "job_id": job_id,
                "company_id": "process-restart-company",
                "provider": "fixture",
                "tenant": "fixture",
                "requisition": "process-restart-req-1",
                "url": "https://jobs.example.invalid/process-restart-job",
            },
            {
                "id": "process-restart-route-mirror",
                "job_id": job_id,
                "company_id": "process-restart-company",
                "provider": "fixture",
                "tenant": "fixture",
                "requisition": "process-restart-req-mirror",
                "url": "https://jobs.example.invalid/process-restart-job-mirror",
            },
        ])
        connection.execute(m.postings.insert(), [
            {
                "id": "process-restart-posting-primary",
                "job_id": job_id,
                "source": "Fixture Board",
                "source_job_id": "process-restart-source-1",
                "source_url": "https://jobs.example.invalid/process-restart-job",
                "application_url": "https://jobs.example.invalid/process-restart-job",
                "raw": {"posted_at": day},
                "fetched_at": "2026-12-14T14:00:00Z",
            },
            {
                "id": "process-restart-posting-mirror",
                "job_id": job_id,
                "source": "Fixture Board Mirror",
                "source_job_id": "process-restart-source-1-copy",
                "source_url": "https://jobs.example.invalid/process-restart-job-copy",
                "application_url": "https://jobs.example.invalid/process-restart-job",
                "raw": {"posted_at": day},
                "fetched_at": "2026-12-14T14:05:00Z",
            },
        ])
        for profile_id in (reviewed_profile, snoozed_profile):
            profile = store.profile(profile_id)
            connection.execute(m.matches.insert(), {
                "id": f"process-restart-match-{profile_id}",
                "job_id": job_id,
                "profile_id": profile_id,
                "profile_version": profile["version"],
                "score": 80,
                "missing": ["salary not provided"],
                "components": {"matched": ["Python matches approved evidence"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity(
                    "profile-audit", "MATCH_SCORED", profile_id, job_id,
                    profile["version"],
                ),
                "entity_id": profile_id,
                "action": "MATCH_SCORED",
                "payload": {
                    "job_id": job_id,
                    "profile_version": profile["version"],
                },
                "timestamp": match_at,
            })


def _inbox(client, profile_id):
    response = client.get(
        f"/profiles/{profile_id}/daily-review-inbox",
        params={"day": day, "timezone": timezone_name, "limit": 25},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _decision(client, profile_id, *, status, request_id, profile_version,
              snooze=None):
    body = {
        "status": status,
        "request_id": request_id,
        "expected_profile_version": profile_version,
        "day": day,
        "timezone": timezone_name,
    }
    if snooze is not None:
        body["snooze_until"] = snooze
    return client.put(
        f"/profiles/{profile_id}/daily-review-inbox/{job_id}/decision",
        json=body,
    )


def _cutoff_summary(batch):
    return {
        "day": batch["day"],
        "timezone": batch["timezone"],
        "cutoff_start": batch["cutoff_start"],
        "cutoff_end": batch["cutoff_end"],
    }


def _item_summary(batch):
    items = batch["items"]
    return {
        "job_ids": [item["job_id"] for item in items],
        "kinds": [item["kind"] for item in items],
        "event_at": [item["event_at"] for item in items],
        "match_rationale": [item["match_rationale"] for item in items],
        "source_sources": [sorted(
            evidence["source"] for evidence in item["source_evidence"]
        ) for item in items],
        "source_counts": [len(item["source_evidence"]) for item in items],
        "unknowns": [item["unknowns"] for item in items],
        "has_more": batch["has_more"],
        "candidate_scan_truncated": batch["candidate_scan_truncated"],
    }


def _assert_cutoff(batch):
    assert batch["day"] == day, batch
    assert batch["timezone"] == timezone_name, batch
    assert batch["cutoff_start"] == EXPECTED_CUTOFF_START, batch
    assert batch["cutoff_end"] == EXPECTED_CUTOFF_END, batch


def _assert_empty_side_effects(store):
    assert _rows(store, m.applications) == []
    assert _rows(store, m.operations) == []
    assert _rows(store, m.documents) == []
    assert _rows(store, m.attempts) == []
    non_decision = _rows(
        store, m.audit, where=(m.audit.c.action != "DAILY_REVIEW_DECISION"),
    )
    actions = {row["action"] for row in non_decision}
    assert actions <= {"PROFILE_SAVED", "MATCH_SCORED"}, actions
    for action in actions:
        upper = action.upper()
        assert "SUBMIT" not in upper and "NOTIFICATION" not in upper, action


def _assert_expected_events(store):
    events = _decision_events(store)
    assert len(events) == 2, events
    by_entity = {event["entity_id"]: event for event in events}
    expected = {
        identity("daily-review-inbox", reviewed_profile, job_id): {
            "event_id": identity(
                "daily-review-decision", reviewed_profile, job_id, reviewed_request,
            ),
            "status": "REVIEWED",
            "snooze_until": None,
        },
        identity("daily-review-inbox", snoozed_profile, job_id): {
            "event_id": identity(
                "daily-review-decision", snoozed_profile, job_id, snoozed_request,
            ),
            "status": "SNOOZED",
            "snooze_until": snooze_until,
        },
    }
    assert set(by_entity) == set(expected), by_entity
    for entity_id, wanted in expected.items():
        event = by_entity[entity_id]
        assert event["id"] == wanted["event_id"], event
        assert event["action"] == "DAILY_REVIEW_DECISION", event
        assert event["payload"]["status"] == wanted["status"], event
        assert event["payload"]["snooze_until"] == wanted["snooze_until"], event
        assert event["payload"]["sequence"] == 1, event
    return events


def _run_write(store, client):
    initial = {}
    for profile_id in (reviewed_profile, snoozed_profile, empty_profile):
        batch = _inbox(client, profile_id)
        _assert_cutoff(batch)
        initial[profile_id] = batch
    for profile_id in (reviewed_profile, snoozed_profile):
        batch = initial[profile_id]
        assert _item_summary(batch) == {
            "job_ids": [job_id],
            "kinds": ["NEW_MATCH"],
            "event_at": [match_at],
            "match_rationale": [["Python matches approved evidence"]],
            "source_sources": [[
                "Fixture Board", "Fixture Board Mirror",
            ]],
            "source_counts": [2],
            "unknowns": [["salary not provided"]],
            "has_more": False,
            "candidate_scan_truncated": False,
        }, _item_summary(batch)
    empty_batch = initial[empty_profile]
    assert empty_batch["items"] == [], empty_batch
    assert empty_batch["has_more"] is False
    assert empty_batch["candidate_scan_truncated"] is False
    assert _decision_events(store) == []

    baseline = _business_state(store)
    reviewed_version = initial[reviewed_profile]["profile_version"]
    snoozed_version = initial[snoozed_profile]["profile_version"]
    assert len(reviewed_version) == 64 and len(snoozed_version) == 64

    reviewed = _decision(
        client, reviewed_profile, status="REVIEWED",
        request_id=reviewed_request, profile_version=reviewed_version,
    )
    assert reviewed.status_code == 200, reviewed.text
    reviewed_replay = _decision(
        client, reviewed_profile, status="REVIEWED",
        request_id=reviewed_request, profile_version=reviewed_version,
    )
    assert reviewed_replay.status_code == 200, reviewed_replay.text
    assert reviewed_replay.json() == reviewed.json()
    assert reviewed.json()["status"] == "REVIEWED"
    assert reviewed.json()["snooze_until"] is None
    assert len(_decision_events(store)) == 1

    snoozed = _decision(
        client, snoozed_profile, status="SNOOZED",
        request_id=snoozed_request, profile_version=snoozed_version,
        snooze=snooze_until,
    )
    assert snoozed.status_code == 200, snoozed.text
    snoozed_replay = _decision(
        client, snoozed_profile, status="SNOOZED",
        request_id=snoozed_request, profile_version=snoozed_version,
        snooze=snooze_until,
    )
    assert snoozed_replay.status_code == 200, snoozed_replay.text
    assert snoozed_replay.json() == snoozed.json()
    assert snoozed.json()["status"] == "SNOOZED"
    assert snoozed.json()["snooze_until"] == snooze_until
    conflict = _decision(
        client, snoozed_profile, status="REVIEWED",
        request_id=snoozed_request, profile_version=snoozed_version,
    )
    assert conflict.status_code == 409, conflict.text
    events = _assert_expected_events(store)

    after_decision_batches = {}
    for profile_id in (reviewed_profile, snoozed_profile, empty_profile):
        batch = _inbox(client, profile_id)
        _assert_cutoff(batch)
        assert batch["items"] == [], (profile_id, batch)
        assert batch["has_more"] is False
        after_decision_batches[profile_id] = _item_summary(batch)
    assert _business_state(store) == baseline
    _assert_empty_side_effects(store)
    assert store.assert_workspace_mode("FIXTURE") is None
    workspace_mode = store.workspace_status()["operation_mode"]
    assert workspace_mode == "FIXTURE"
    return {
        "phase": "write",
        "pid": os.getpid(),
        "workspace_mode": workspace_mode,
        "cutoffs": {
            profile_id: _cutoff_summary(batch)
            for profile_id, batch in initial.items()
        },
        "initial_items": {
            profile_id: _item_summary(batch)
            for profile_id, batch in initial.items()
        },
        "after_decision_items": after_decision_batches,
        "profile_versions": {
            reviewed_profile: reviewed_version,
            snoozed_profile: snoozed_version,
        },
        "reviewed": reviewed.json(),
        "reviewed_replay": reviewed_replay.json(),
        "snoozed": snoozed.json(),
        "snoozed_replay": snoozed_replay.json(),
        "conflict_status": conflict.status_code,
        "decision_events": events,
        "side_effects": {
            "applications": 0,
            "operations": 0,
            "documents": 0,
            "attempts": 0,
        },
        "business_state_unchanged": True,
    }


def _run_reopen(store, client):
    before = _business_state(store)
    events_before = _assert_expected_events(store)
    cutoffs = {}
    visible_items = {}
    for profile_id in (reviewed_profile, snoozed_profile, empty_profile):
        batch = _inbox(client, profile_id)
        _assert_cutoff(batch)
        assert batch["items"] == [], (profile_id, batch)
        assert batch["has_more"] is False
        cutoffs[profile_id] = _cutoff_summary(batch)
        visible_items[profile_id] = _item_summary(batch)

    reviewed_version = store.profile(reviewed_profile)["version"]
    snoozed_version = store.profile(snoozed_profile)["version"]
    assert len(reviewed_version) == 64 and len(snoozed_version) == 64
    reviewed_replay = _decision(
        client, reviewed_profile, status="REVIEWED",
        request_id=reviewed_request, profile_version=reviewed_version,
    )
    assert reviewed_replay.status_code == 200, reviewed_replay.text
    assert reviewed_replay.json()["status"] == "REVIEWED"
    assert reviewed_replay.json()["snooze_until"] is None
    snoozed_replay = _decision(
        client, snoozed_profile, status="SNOOZED",
        request_id=snoozed_request, profile_version=snoozed_version,
        snooze=snooze_until,
    )
    assert snoozed_replay.status_code == 200, snoozed_replay.text
    assert snoozed_replay.json()["status"] == "SNOOZED"
    assert snoozed_replay.json()["snooze_until"] == snooze_until
    conflict = _decision(
        client, snoozed_profile, status="REVIEWED",
        request_id=snoozed_request, profile_version=snoozed_version,
    )
    assert conflict.status_code == 409, conflict.text
    events = _assert_expected_events(store)
    assert events == events_before
    assert _business_state(store) == before
    _assert_empty_side_effects(store)
    assert store.assert_workspace_mode("FIXTURE") is None
    workspace_mode = store.workspace_status()["operation_mode"]
    assert workspace_mode == "FIXTURE"
    return {
        "phase": "reopen",
        "pid": os.getpid(),
        "workspace_mode": workspace_mode,
        "cutoffs": cutoffs,
        "visible_items": visible_items,
        "profile_versions": {
            reviewed_profile: reviewed_version,
            snoozed_profile: snoozed_version,
        },
        "reviewed": reviewed_replay.json(),
        "reviewed_replay": reviewed_replay.json(),
        "snoozed": snoozed_replay.json(),
        "snoozed_replay": snoozed_replay.json(),
        "conflict_status": conflict.status_code,
        "decision_events": events,
        "side_effects": {
            "applications": 0,
            "operations": 0,
            "documents": 0,
            "attempts": 0,
        },
        "business_state_unchanged": True,
    }


def main():
    if phase == "write":
        if Path(database_url.removeprefix("sqlite:///")).exists():
            raise AssertionError("write phase requires a fresh database file")
        store = Store(database_url)
        try:
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            _seed_fixture(store)
            with patch(
                "smtplib.SMTP_SSL",
                side_effect=AssertionError("email delivery must not run"),
            ), patch(
                "smtplib.SMTP",
                side_effect=AssertionError("email delivery must not run"),
            ), patch(
                "services.notifications.runner.run_once",
                side_effect=AssertionError("notification delivery must not run"),
            ), patch(
                "services.notifications.providers.create_provider",
                side_effect=AssertionError("notification provider must not run"),
            ), patch(
                "apps.api.daily_review_inbox_routes.datetime", _FrozenDateTime,
            ):
                app = create_app(
                    store, MOCK_ORIGIN, output_dir, operation_mode="FIXTURE",
                )
                with TestClient(app) as client:
                    result = _run_write(store, client)
        finally:
            store.engine.dispose()
    elif phase == "reopen":
        store = Store(database_url)
        try:
            assert store.assert_workspace_mode("FIXTURE") is None
            workspace_status = store.workspace_status()
            assert workspace_status["state"] == "ACTIVE"
            assert workspace_status["operation_mode"] == "FIXTURE"
            with patch(
                "smtplib.SMTP_SSL",
                side_effect=AssertionError("email delivery must not run"),
            ), patch(
                "smtplib.SMTP",
                side_effect=AssertionError("email delivery must not run"),
            ), patch(
                "services.notifications.runner.run_once",
                side_effect=AssertionError("notification delivery must not run"),
            ), patch(
                "services.notifications.providers.create_provider",
                side_effect=AssertionError("notification provider must not run"),
            ), patch(
                "apps.api.daily_review_inbox_routes.datetime", _FrozenDateTime,
            ):
                app = create_app(
                    store, MOCK_ORIGIN, output_dir, operation_mode="FIXTURE",
                )
                with TestClient(app) as client:
                    result = _run_reopen(store, client)
        finally:
            store.engine.dispose()
    else:
        raise AssertionError(f"unsupported phase: {phase}")
    print("RESULT: " + json.dumps(result, sort_keys=True), flush=True)


main()
'''


def _child_environment():
    environment = {
        **{
            key: os.environ[key]
            for key in (
                "PATH", "SYSTEMROOT", "SystemDrive", "WINDIR", "TEMP", "TMP",
                "LOCALAPPDATA", "APPDATA", "PYTHONPATH",
            )
            if key in os.environ
        },
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_NOTIFICATIONS_ENABLED": "0",
    }
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        str(ROOT) if not existing else str(ROOT) + os.pathsep + existing
    )
    return environment


def _run_child(phase, database_url, root, *, timeout=60):
    arguments = [
        sys.executable,
        "-B",
        "-c",
        _CHILD_SCRIPT,
        phase,
        database_url,
        str(root),
        DAY,
        TIMEZONE,
        AS_OF,
        SNOOZE_UNTIL,
        JOB_ID,
        REVIEWED_PROFILE,
        SNOOZED_PROFILE,
        EMPTY_PROFILE,
        REVIEW_REQUEST,
        SNOOZE_REQUEST,
        MATCH_AT,
    ]
    process = subprocess.Popen(
        arguments,
        cwd=ROOT,
        env=_child_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
            raise AssertionError(
                f"{phase} child exceeded {timeout}s\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            ) from None
    finally:
        if process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
    assert process.returncode == 0, (
        f"{phase} child exited {process.returncode}\n"
        f"stdout:\n{stdout}\nstderr:\n{stderr}"
    )
    lines = [
        line for line in stdout.splitlines()
        if line.startswith("RESULT: ")
    ]
    assert len(lines) == 1, (
        f"{phase} child must emit exactly one RESULT line\n"
        f"stdout:\n{stdout}\nstderr:\n{stderr}"
    )
    return json.loads(lines[0][len("RESULT: "):])


def _database_snapshot(database_url):
    store = Store(database_url)
    try:
        snapshot = {}
        with store.engine.connect() as connection:
            for table_name in (
                "workspace_identity",
                "career_profiles",
                "profile_versions",
                "career_facts",
                "companies",
                "canonical_jobs",
                "application_routes",
                "job_postings",
                "job_matches",
                "applications",
                "worker_operations",
                "documents",
                "application_attempts",
                "audit_events",
            ):
                table = m.metadata.tables[table_name]
                order = list(table.primary_key.columns) or list(table.columns)
                snapshot[table_name] = [
                    dict(row)
                    for row in connection.execute(
                        select(table).order_by(*order)
                    ).mappings()
                ]
            return snapshot
    finally:
        store.engine.dispose()


def test_reviewed_and_snoozed_daily_review_decisions_survive_real_process_restart(tmp_path):
    database_path = tmp_path / "daily-review-process-restart.sqlite"
    database_url = f"sqlite:///{database_path.as_posix()}"
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    assert not database_path.exists()

    write_result = _run_child("write", database_url, output_dir)
    assert write_result["phase"] == "write"
    assert type(write_result["pid"]) is int and write_result["pid"] > 0
    assert write_result["workspace_mode"] == "FIXTURE"
    assert database_path.exists()
    write_snapshot = _database_snapshot(database_url)

    reopen_result = _run_child("reopen", database_url, output_dir)
    assert reopen_result["phase"] == "reopen"
    assert type(reopen_result["pid"]) is int and reopen_result["pid"] > 0
    assert reopen_result["pid"] != write_result["pid"]
    assert reopen_result["workspace_mode"] == "FIXTURE"
    reopen_snapshot = _database_snapshot(database_url)
    assert reopen_snapshot == write_snapshot

    expected_cutoff = {
        "day": DAY,
        "timezone": TIMEZONE,
        "cutoff_start": EXPECTED_CUTOFF_START,
        "cutoff_end": EXPECTED_CUTOFF_END,
    }
    for profile_id in (REVIEWED_PROFILE, SNOOZED_PROFILE, EMPTY_PROFILE):
        assert write_result["cutoffs"][profile_id] == expected_cutoff
        assert reopen_result["cutoffs"][profile_id] == expected_cutoff
    assert write_result["cutoffs"] == reopen_result["cutoffs"]

    expected_item = {
        "job_ids": [JOB_ID],
        "kinds": ["NEW_MATCH"],
        "event_at": [MATCH_AT],
        "match_rationale": [["Python matches approved evidence"]],
        "source_sources": [["Fixture Board", "Fixture Board Mirror"]],
        "source_counts": [2],
        "unknowns": [["salary not provided"]],
        "has_more": False,
        "candidate_scan_truncated": False,
    }
    for profile_id in (REVIEWED_PROFILE, SNOOZED_PROFILE):
        assert write_result["initial_items"][profile_id] == expected_item
    assert write_result["initial_items"][EMPTY_PROFILE] == {
        "job_ids": [],
        "kinds": [],
        "event_at": [],
        "match_rationale": [],
        "source_sources": [],
        "source_counts": [],
        "unknowns": [],
        "has_more": False,
        "candidate_scan_truncated": False,
    }
    for profile_id in (REVIEWED_PROFILE, SNOOZED_PROFILE, EMPTY_PROFILE):
        assert write_result["after_decision_items"][profile_id]["job_ids"] == []
        assert reopen_result["visible_items"][profile_id]["job_ids"] == []
        assert write_result["after_decision_items"][profile_id]["has_more"] is False
        assert reopen_result["visible_items"][profile_id]["has_more"] is False

    assert write_result["profile_versions"] == reopen_result["profile_versions"]
    for version in write_result["profile_versions"].values():
        assert len(version) == 64
        assert all(character in "0123456789abcdef" for character in version)

    assert write_result["reviewed"] == reopen_result["reviewed"]
    assert write_result["reviewed_replay"] == reopen_result["reviewed_replay"]
    assert write_result["reviewed"] == write_result["reviewed_replay"]
    assert write_result["reviewed"]["status"] == "REVIEWED"
    assert write_result["reviewed"]["snooze_until"] is None

    assert write_result["snoozed"] == reopen_result["snoozed"]
    assert write_result["snoozed_replay"] == reopen_result["snoozed_replay"]
    assert write_result["snoozed"] == write_result["snoozed_replay"]
    assert write_result["snoozed"]["status"] == "SNOOZED"
    assert write_result["snoozed"]["snooze_until"] == SNOOZE_UNTIL

    assert write_result["conflict_status"] == 409
    assert reopen_result["conflict_status"] == 409
    assert write_result["decision_events"] == reopen_result["decision_events"]
    decision_events = write_result["decision_events"]
    assert len(decision_events) == 2
    events_by_entity = {
        event["entity_id"]: event for event in decision_events
    }
    assert set(events_by_entity) == {
        identity("daily-review-inbox", REVIEWED_PROFILE, JOB_ID),
        identity("daily-review-inbox", SNOOZED_PROFILE, JOB_ID),
    }
    reviewed_event = events_by_entity[
        identity("daily-review-inbox", REVIEWED_PROFILE, JOB_ID)
    ]
    snoozed_event = events_by_entity[
        identity("daily-review-inbox", SNOOZED_PROFILE, JOB_ID)
    ]
    assert reviewed_event["id"] == identity(
        "daily-review-decision", REVIEWED_PROFILE, JOB_ID, REVIEW_REQUEST,
    )
    assert reviewed_event["payload"] == {
        "status": "REVIEWED",
        "snooze_until": None,
        "sequence": 1,
    }
    assert snoozed_event["id"] == identity(
        "daily-review-decision", SNOOZED_PROFILE, JOB_ID, SNOOZE_REQUEST,
    )
    assert snoozed_event["payload"] == {
        "status": "SNOOZED",
        "snooze_until": SNOOZE_UNTIL,
        "sequence": 1,
    }

    for result in (write_result, reopen_result):
        assert result["business_state_unchanged"] is True
        assert result["side_effects"] == {
            "applications": 0,
            "operations": 0,
            "documents": 0,
            "attempts": 0,
        }

    audit_events = reopen_snapshot["audit_events"]
    decision_rows = [
        row for row in audit_events
        if row["action"] == "DAILY_REVIEW_DECISION"
    ]
    assert len(decision_rows) == 2
    assert {row["action"] for row in audit_events} <= {
        "PROFILE_SAVED", "MATCH_SCORED", "DAILY_REVIEW_DECISION",
    }
    for table_name in (
        "applications", "worker_operations", "documents", "application_attempts",
    ):
        assert reopen_snapshot[table_name] == [], table_name

    store = Store(database_url)
    try:
        reviewed_readback = read_review_decisions(
            store, REVIEWED_PROFILE, [JOB_ID],
        )
        snoozed_readback = read_review_decisions(
            store, SNOOZED_PROFILE, [JOB_ID],
        )
        empty_readback = read_review_decisions(
            store, EMPTY_PROFILE, [JOB_ID],
        )
    finally:
        store.engine.dispose()
    assert reviewed_readback[JOB_ID]["status"] == "REVIEWED"
    assert reviewed_readback[JOB_ID]["snooze_until"] is None
    assert snoozed_readback[JOB_ID]["status"] == "SNOOZED"
    assert snoozed_readback[JOB_ID]["snooze_until"] == SNOOZE_UNTIL
    assert empty_readback == {}

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        database_path.name, output_dir.name,
    ]
    assert list(output_dir.iterdir()) == []
