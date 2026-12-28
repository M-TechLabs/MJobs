"""Route-level cutoff boundary proof for the daily review inbox (#461)."""

from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.daily_review_inbox_routes import create_daily_review_inbox_router
from packages.persistence import models as m
from packages.persistence.store import Store, identity


NOW = datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc)
PROFILE_ID = "cutoff-profile-461"
JOB_ID = "cutoff-job-461"
FUTURE_DAY = "2026-12-15"
FUTURE_START = "2026-12-15T00:00:00+00:00"


def test_get_future_local_day_returns_empty_non_inverted_cutoff(tmp_path):
    database_url = f"sqlite:///{(tmp_path / 'cutoff.sqlite').as_posix()}"
    store = Store(database_url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    try:
        store.save_profile({
            "id": PROFILE_ID,
            "name": "Cutoff Fixture",
            "email": "cutoff@example.invalid",
            "facts": [],
            "answers": [],
        })
        profile = store.profile(PROFILE_ID)
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert(), {
                "id": "cutoff-company-461",
                "name": "Cutoff Fixture Employer",
                "domain": "example.invalid",
                "parent_company_id": None,
                "relationship_type": None,
            })
            connection.execute(m.jobs.insert(), {
                "id": JOB_ID,
                "company_id": "cutoff-company-461",
                "requisition": "cutoff-req-461",
                "title": "Future Cutoff Role",
                "description": "Synthetic future cutoff role description",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            connection.execute(m.routes.insert(), {
                "id": "cutoff-route-461",
                "job_id": JOB_ID,
                "company_id": "cutoff-company-461",
                "provider": "fixture",
                "tenant": "fixture",
                "requisition": "cutoff-req-461",
                "url": "https://jobs.example.invalid/cutoff-461",
            })
            connection.execute(m.postings.insert(), {
                "id": "cutoff-posting-461",
                "job_id": JOB_ID,
                "source": "Fixture Board",
                "source_job_id": "cutoff-source-461",
                "source_url": "https://jobs.example.invalid/cutoff-461",
                "application_url": "https://jobs.example.invalid/cutoff-461",
                "raw": {"posted_at": FUTURE_DAY},
                "fetched_at": "2026-12-14T14:00:00Z",
            })
            connection.execute(m.matches.insert(), {
                "id": "cutoff-match-461",
                "job_id": JOB_ID,
                "profile_id": PROFILE_ID,
                "profile_version": profile["version"],
                "score": 80,
                "missing": ["salary not provided"],
                "components": {"matched": ["Python matches approved evidence"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", PROFILE_ID,
                               JOB_ID, profile["version"]),
                "entity_id": PROFILE_ID,
                "action": "MATCH_SCORED",
                "payload": {"job_id": JOB_ID, "profile_version": profile["version"]},
                "timestamp": FUTURE_START,
            })

        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(store, clock=lambda: NOW))
        with TestClient(app) as client:
            params = {"day": FUTURE_DAY, "timezone": "UTC", "limit": 25}
            first = client.get(
                f"/profiles/{PROFILE_ID}/daily-review-inbox", params=params,
            )
            second = client.get(
                f"/profiles/{PROFILE_ID}/daily-review-inbox", params=params,
            )
        assert first.status_code == 200, first.text
        payload = first.json()
        assert payload["day"] == FUTURE_DAY
        assert payload["timezone"] == "UTC"
        assert payload["profile_version"] == profile["version"]
        assert payload["cutoff_start"] == FUTURE_START
        assert payload["cutoff_end"] == payload["cutoff_start"]
        assert payload["items"] == []
        assert payload["has_more"] is False
        assert payload["candidate_scan_truncated"] is False
        assert second.status_code == 200, second.text
        assert second.json() == payload
    finally:
        store.engine.dispose()
