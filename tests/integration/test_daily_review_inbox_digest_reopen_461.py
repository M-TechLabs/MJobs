"""Synthetic integration proof for durable daily digest replay after reopen (#461)."""

from datetime import datetime, timezone
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.daily_review_inbox_routes import create_daily_review_inbox_router
from packages.persistence import models as m
from packages.persistence.store import Store, identity


NOW = datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc)
DAY = "2026-12-14"
ZONE = "UTC"
PROFILE_A = "digest-profile-a"
PROFILE_B = "digest-profile-b"
PROFILE_EMPTY = "digest-profile-empty"
JOB_ID = "digest-job-1"


def _application_and_operation_state(store):
    with store.engine.connect() as connection:
        applications = [tuple(row) for row in connection.execute(
            select(m.applications.c.id, m.applications.c.profile_id,
                   m.applications.c.job_id, m.applications.c.state,
                   m.applications.c.submitted_at).order_by(m.applications.c.id))]
        operations = [tuple(row) for row in connection.execute(
            select(m.operations.c.id, m.operations.c.kind,
                   m.operations.c.entity_id).order_by(m.operations.c.id))]
    return applications, operations


def _decision_events(store):
    with store.engine.connect() as connection:
        return [tuple(row) for row in connection.execute(
            select(m.audit.c.id, m.audit.c.entity_id, m.audit.c.payload)
            .where(m.audit.c.action == "DAILY_REVIEW_DECISION")
            .order_by(m.audit.c.id))]


def _canonical_state(store):
    with store.engine.connect() as connection:
        return {
            "jobs": [tuple(row) for row in connection.execute(
                select(m.jobs.c.id).order_by(m.jobs.c.id))],
            "matches": [tuple(row) for row in connection.execute(
                select(m.matches.c.id, m.matches.c.job_id, m.matches.c.profile_id,
                       m.matches.c.profile_version, m.matches.c.score)
                .order_by(m.matches.c.id))],
            "postings": [tuple(row) for row in connection.execute(
                select(m.postings.c.id, m.postings.c.job_id).order_by(m.postings.c.id))],
            "routes": [tuple(row) for row in connection.execute(
                select(m.routes.c.id, m.routes.c.job_id).order_by(m.routes.c.id))],
            "applications_operations": _application_and_operation_state(store),
        }


def _get_inbox(client, profile_id):
    return client.get(f"/profiles/{profile_id}/daily-review-inbox", params={
        "day": DAY, "timezone": ZONE, "limit": 25,
    })


def _decision(client, profile_id, *, status, request_id, profile_version, snooze_until=None):
    body = {
        "status": status,
        "request_id": request_id,
        "expected_profile_version": profile_version,
        "day": DAY,
        "timezone": ZONE,
    }
    if snooze_until is not None:
        body["snooze_until"] = snooze_until
    return client.put(
        f"/profiles/{profile_id}/daily-review-inbox/{JOB_ID}/decision", json=body,
    )


def test_reviewed_and_snoozed_digest_state_survives_reopen_replay_and_empty_cutoff(tmp_path):
    database_url = f"sqlite:///{(tmp_path / 'digest.sqlite').as_posix()}"
    store = Store(database_url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    try:
        for profile_id, name in ((PROFILE_A, "Digest Fixture A"),
                                 (PROFILE_B, "Digest Fixture B"),
                                 (PROFILE_EMPTY, "Digest Fixture Empty")):
            store.save_profile({"id": profile_id, "name": name,
                                "email": f"{profile_id}@example.invalid",
                                "facts": [], "answers": []})
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert(), {
                "id": "digest-company", "name": "Fixture Employer",
                "domain": "example.invalid", "parent_company_id": None,
                "relationship_type": None,
            })
            connection.execute(m.jobs.insert(), {
                "id": JOB_ID, "company_id": "digest-company", "requisition": "digest-req-1",
                "title": "Synthetic Digest Role",
                "description": "Synthetic digest role description",
                "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            connection.execute(m.routes.insert(), {
                "id": "digest-route", "job_id": JOB_ID, "company_id": "digest-company",
                "provider": "fixture", "tenant": "fixture", "requisition": "digest-req-1",
                "url": "https://jobs.example.invalid/digest-job",
            })
            connection.execute(m.postings.insert(), [
                {
                    "id": "digest-posting-1", "job_id": JOB_ID, "source": "Fixture Board",
                    "source_job_id": "digest-source-1",
                    "source_url": "https://jobs.example.invalid/digest-job",
                    "application_url": "https://jobs.example.invalid/digest-job",
                    "raw": {"posted_at": DAY}, "fetched_at": "2026-12-14T14:00:00Z",
                },
                {
                    "id": "digest-posting-2", "job_id": JOB_ID, "source": "Fixture Board Mirror",
                    "source_job_id": "digest-source-1-copy",
                    "source_url": "https://jobs.example.invalid/digest-job-copy",
                    "application_url": "https://jobs.example.invalid/digest-job",
                    "raw": {"posted_at": DAY}, "fetched_at": "2026-12-14T14:05:00Z",
                },
            ])
            versions = {}
            for profile_id in (PROFILE_A, PROFILE_B):
                profile = store.profile(profile_id)
                versions[profile_id] = profile["version"]
                connection.execute(m.matches.insert(), {
                    "id": f"digest-match-{profile_id}", "job_id": JOB_ID,
                    "profile_id": profile_id, "profile_version": profile["version"],
                    "score": 80, "missing": ["salary not provided"],
                    "components": {"matched": ["Python matches approved evidence"]},
                })
                connection.execute(m.audit.insert(), {
                    "id": identity("profile-audit", "MATCH_SCORED", profile_id,
                                   JOB_ID, profile["version"]),
                    "entity_id": profile_id, "action": "MATCH_SCORED",
                    "payload": {"job_id": JOB_ID, "profile_version": profile["version"]},
                    "timestamp": "2026-12-14T15:00:00+00:00",
                })
        baseline = _canonical_state(store)
        assert _decision_events(store) == []
        assert baseline["jobs"] == [(JOB_ID,)]
        assert baseline["applications_operations"] == ([], [])

        with patch("smtplib.SMTP_SSL", side_effect=AssertionError("email delivery must not run")), \
                patch("services.notifications.runner.run_once",
                      side_effect=AssertionError("provider delivery must not run")):
            app = FastAPI()
            app.include_router(create_daily_review_inbox_router(store, clock=lambda: NOW))
            client = TestClient(app)
            try:
                initial_a = _get_inbox(client, PROFILE_A)
                initial_b = _get_inbox(client, PROFILE_B)
                initial_empty = _get_inbox(client, PROFILE_EMPTY)
                for response in (initial_a, initial_b):
                    assert response.status_code == 200, response.text
                    assert [item["job_id"] for item in response.json()["items"]] == [JOB_ID]
                assert initial_empty.status_code == 200, initial_empty.text
                assert initial_empty.json()["items"] == []
                assert initial_empty.json()["has_more"] is False
                cutoff = (initial_a.json()["cutoff_start"], initial_a.json()["cutoff_end"])
                assert cutoff == (initial_b.json()["cutoff_start"], initial_b.json()["cutoff_end"])
                assert cutoff == (initial_empty.json()["cutoff_start"],
                                  initial_empty.json()["cutoff_end"])
                assert cutoff[0] == "2026-12-14T00:00:00+00:00"
                assert cutoff[1] == "2026-12-14T20:00:00+00:00"

                reviewed = _decision(
                    client, PROFILE_A, status="REVIEWED",
                    request_id="digest-review-a", profile_version=versions[PROFILE_A],
                )
                reviewed_replay = _decision(
                    client, PROFILE_A, status="REVIEWED",
                    request_id="digest-review-a", profile_version=versions[PROFILE_A],
                )
                assert reviewed.status_code == 200, reviewed.text
                assert reviewed_replay.status_code == 200, reviewed_replay.text
                assert reviewed.json() == reviewed_replay.json()
                assert reviewed.json()["status"] == "REVIEWED"
                reviewed_events = _decision_events(store)
                assert len(reviewed_events) == 1
                assert reviewed_events[0][1] == identity(
                    "daily-review-inbox", PROFILE_A, JOB_ID,
                )
                assert reviewed_events[0][2]["status"] == "REVIEWED"
                assert reviewed_events[0][2]["sequence"] == 1
                assert reviewed_events[0][0] == identity(
                    "daily-review-decision", PROFILE_A, JOB_ID, "digest-review-a",
                )
                empty_a = _get_inbox(client, PROFILE_A)
                assert empty_a.status_code == 200, empty_a.text
                assert empty_a.json()["items"] == []
                assert empty_a.json()["has_more"] is False
                assert (empty_a.json()["cutoff_start"],
                        empty_a.json()["cutoff_end"]) == cutoff
                assert _canonical_state(store) == baseline

                snoozed = _decision(
                    client, PROFILE_B, status="SNOOZED",
                    request_id="digest-snooze-b", profile_version=versions[PROFILE_B],
                    snooze_until="2026-12-15T00:00:00+00:00",
                )
                snoozed_replay = _decision(
                    client, PROFILE_B, status="SNOOZED",
                    request_id="digest-snooze-b", profile_version=versions[PROFILE_B],
                    snooze_until="2026-12-15T00:00:00+00:00",
                )
                assert snoozed.status_code == 200, snoozed.text
                assert snoozed_replay.status_code == 200, snoozed_replay.text
                assert snoozed.json() == snoozed_replay.json()
                assert snoozed.json()["status"] == "SNOOZED"
                snoozed_events = _decision_events(store)
                assert len(snoozed_events) == 2
                events_by_entity = {row[1]: row for row in snoozed_events}
                snoozed_event = events_by_entity[identity(
                    "daily-review-inbox", PROFILE_B, JOB_ID,
                )]
                assert snoozed_event[0] == identity(
                    "daily-review-decision", PROFILE_B, JOB_ID, "digest-snooze-b",
                )
                assert snoozed_event[2]["status"] == "SNOOZED"
                assert snoozed_event[2]["sequence"] == 1
                empty_b = _get_inbox(client, PROFILE_B)
                assert empty_b.status_code == 200, empty_b.text
                assert empty_b.json()["items"] == []
                assert empty_b.json()["has_more"] is False
                assert (empty_b.json()["cutoff_start"],
                        empty_b.json()["cutoff_end"]) == cutoff
                assert _canonical_state(store) == baseline
            finally:
                client.close()

            store.engine.dispose()
            store = Store(database_url)
            app_reopened = FastAPI()
            app_reopened.include_router(
                create_daily_review_inbox_router(store, clock=lambda: NOW),
            )
            reopened_client = TestClient(app_reopened)
            try:
                for profile_id in (PROFILE_A, PROFILE_B, PROFILE_EMPTY):
                    reopened = _get_inbox(reopened_client, profile_id)
                    assert reopened.status_code == 200, reopened.text
                    assert reopened.json()["items"] == []
                    assert reopened.json()["has_more"] is False
                    assert (reopened.json()["cutoff_start"],
                            reopened.json()["cutoff_end"]) == cutoff
                reviewed_reopened = _decision(
                    reopened_client, PROFILE_A, status="REVIEWED",
                    request_id="digest-review-a", profile_version=versions[PROFILE_A],
                )
                snoozed_reopened = _decision(
                    reopened_client, PROFILE_B, status="SNOOZED",
                    request_id="digest-snooze-b", profile_version=versions[PROFILE_B],
                    snooze_until="2026-12-15T00:00:00+00:00",
                )
                assert reviewed_reopened.status_code == 200, reviewed_reopened.text
                assert reviewed_reopened.json() == reviewed.json()
                assert snoozed_reopened.status_code == 200, snoozed_reopened.text
                assert snoozed_reopened.json() == snoozed.json()
                assert _decision_events(store) == snoozed_events
                assert _canonical_state(store) == baseline
                assert _application_and_operation_state(store) == ([], [])
            finally:
                reopened_client.close()
    finally:
        store.engine.dispose()
