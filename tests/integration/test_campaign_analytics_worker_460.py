"""Reconcile worker-produced campaign and application records in a local fixture."""
from copy import deepcopy
from datetime import datetime
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.search_profiles import get_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


CAMPAIGN_ID = "campaign-analytics-worker"
TENANT = "campaign-analytics-fixture"
SOURCE_LABEL = f"greenhouse:{TENANT}"


def run_campaign_fixture(store, root):
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(deepcopy(PROFILE))
    store.save_profile({**deepcopy(PROFILE), "id": "other", "email": "other@example.test"})
    source_id = configure_source(store, TENANT, jitter_seconds=0)
    app = create_app(store, "http://127.0.0.1:1", root,
                     "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
    environment = {
        "MJOBS_DATABASE_URL": store.url,
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_OUTPUT_DIR": str(root),
        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
    }
    with TestClient(app) as client, patch.dict("os.environ", environment):
        def run_version(number, title):
            saved = client.put("/search-profiles", json={
                "id": CAMPAIGN_ID, "profile_id": "fixture",
                "name": f"Systems campaign v{number}", "include_titles": [title],
                "source_ids": [source_id],
                "campaign_configuration": {
                    "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                    "limits": {"company": number},
                },
            })
            assert saved.status_code == 200, saved.text
            saved_search = get_search_profile(store, CAMPAIGN_ID)
            version = saved_search["criteria"]["campaign_configuration"]["configuration_version"]

            posting = {
                "id": number, "title": title, "content": "<p>Python and SQL.</p>",
                "location": {"name": "Remote"},
                "absolute_url": f"https://job-boards.greenhouse.io/{TENANT}/jobs/{number}",
            }

            def provider(request):
                assert request.url.host == "boards-api.greenhouse.io"
                assert request.method == "GET"
                if request.url.path == f"/v1/boards/{TENANT}/jobs":
                    return httpx.Response(200, json={"jobs": [posting], "meta": {"total": 1}})
                assert request.url.path == f"/v1/boards/{TENANT}"
                return httpx.Response(200, json={"name": "Synthetic Systems"})

            def collect(worker_store, worker_source, profile_id, **kwargs):
                assert (worker_source, profile_id) == (source_id, "fixture")
                return collect_source(worker_store, worker_source, profile_id,
                                      transport=httpx.MockTransport(provider), **kwargs)

            queued = client.post(f"/sources/{source_id}/collect", json={
                "profile_id": "fixture", "search_profile_id": CAMPAIGN_ID,
                "request_id": f"discover-version-{number}",
            })
            assert queued.status_code == 202, queued.text
            operation = queued.json()["operation_id"]
            with patch("workers.tasks.collect_source", side_effect=collect) as collector:
                result = execute_operation(operation)
            assert result["status"] == "COMPLETED", result
            collector.assert_called_once()
            job = next(row for row in store.jobs("fixture") if row["requisition"] == str(number))
            queued = client.post("/applications", json={
                "profile_id": "fixture", "job_id": job["id"], "campaign_id": CAMPAIGN_ID,
                "campaign_configuration_version": version, "tailor_resume": False,
                "request_id": f"prepare-version-{number}",
            })
            assert queued.status_code == 202, queued.text
            prepared = queued.json()
            result = execute_operation(prepared["operation_id"])
            assert result["status"] == "COMPLETED", result
            return operation, prepared["application_id"], version

        first = run_version(1, "Systems Administrator")
        # Elapse the source's polling interval in fixture state without sleeping.
        with store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id)
                               .values(last_attempt=None))
        second = run_version(2, "Network Administrator")
        assert first[2] != second[2]
        for key, status in (("response-1", "RECRUITER_CONTACT"),
                            ("response-1", "RECRUITER_CONTACT"),
                            ("response-2", "RECRUITER_CONTACT"),
                            ("interview", "INTERVIEW"), ("offer", "OFFER")):
            updated = client.put(f"/profiles/fixture/applications/{first[1]}/tracking/status",
                                 json={"status": status, "request_id": key})
            assert updated.status_code == 200, updated.text
    return source_id, first, second


def test_worker_runs_and_later_events_reconcile_across_campaign_versions(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'campaign-analytics.db').as_posix()}")
    try:
        source_id, first, second = run_campaign_fixture(store, tmp_path)
        # Place an outcome on a separate UTC day to exercise a day with no run.
        offer_id = identity("application-tracking-event", "fixture", first[1], "offer")
        with store.engine.begin() as connection:
            connection.execute(update(m.audit).where(m.audit.c.id == offer_id).values(
                timestamp="2025-01-02T03:04:05+00:00"))
        with store.engine.connect() as connection:
            runs = dict(connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.entity_id == "fixture", m.audit.c.action == "SEARCH_RUN_COMPLETED",
            )).all())
            tracking = dict(connection.execute(select(m.audit.c.id, m.audit.c.timestamp).where(
                m.audit.c.entity_id == identity("application-tracking", "fixture", first[1]),
                m.audit.c.action == "APPLICATION_PIPELINE_STATUS",
            )).all())
        assert len(runs) == 2
        assert len(tracking) == 4
        assert all(run["source"] == SOURCE_LABEL and run["new_jobs"] == 1 for run in runs.values())
    finally:
        store.engine.dispose()

    reopened = Store(store.url)
    try:
        with TestClient(create_app(reopened, "http://127.0.0.1:1", tmp_path,
                                   operation_mode="FIXTURE")) as client:
            path = "/profiles/fixture/campaign-analytics"
            response = client.get(path)
            assert response.status_code == 200, response.text
            groups = response.json()["campaigns"]
            assert len(groups) == 1, [(row["source"], row["sample_sizes"]) for row in groups]
            group, = groups
            assert group["source"] == source_id
            assert group["source_label"] == SOURCE_LABEL
            assert group["sample_sizes"]["search_runs"] == 2
            assert group["discovered_jobs"] == 2
            assert sum(day["known_new_jobs"] for day in group["time_series"]) == 2
            assert group["applications"] == 2
            assert group["responses"] == group["interviews"] == 1
            assert group["outcomes"] == {"offers": 1, "rejections": 0, "withdrawals": 0, "unknown": 1}
            assert group["sample_sizes"]["raw_application_events"] == 4
            assert group["sample_sizes"]["deduplicated_application_events"] == 3
            daily = group["time_series"]
            assert sum(day["applications"] for day in daily) == 2
            assert sum(day["responses"] for day in daily) == 1
            assert sum(day["interviews"] for day in daily) == 1
            assert sum(day["offers"] for day in daily) == 1
            assert sum(day["rejections"] for day in daily) == 0
            assert sum(day["withdrawals"] for day in daily) == 0
            offer_day, = [day for day in daily if day["date"] == "2025-01-02"]
            assert offer_day["offers"] == 1
            assert offer_day["search_runs"] == 0
            assert offer_day["discovered_jobs"] is None
            drilldown = group["drilldown"]
            assert not drilldown["search_runs_truncated"]
            for operation, application, version in (first, second):
                run_id = f"{operation}:1"
                record, = [row for row in drilldown["search_runs"] if row["run_id"] == run_id]
                persisted = runs[identity("search-history", "fixture", run_id)]
                assert record["campaign_configuration_version"] == version
                for field in ("finished_at", "status", "new_jobs", "results", "duplicates"):
                    assert record[field] == persisted[field]
                record, = [row for row in drilldown["applications"] if row["application_id"] == application]
                assert record["campaign_configuration_version"] == version

            for key, records in (("response-1", drilldown["responses"]),
                                 ("interview", drilldown["interviews"]),
                                 ("offer", drilldown["outcomes"]["offers"])):
                record, = records
                assert record["application_id"] == first[1]
                event_id = identity("application-tracking-event", "fixture", first[1], key)
                assert record["event_id"] == event_id
                assert datetime.fromisoformat(record["occurred_at"]) == datetime.fromisoformat(tracking[event_id])
                assert record["campaign_configuration_version"] == first[2]

            second_run = runs[identity("search-history", "fixture", f"{second[0]}:1")]
            later = client.get(path, params={"start_at": second_run["finished_at"]})
            assert later.status_code == 200, later.text
            group, = later.json()["campaigns"]
            assert group["sample_sizes"]["search_runs"] == group["discovered_jobs"] == 1
            assert group["applications"] == group["responses"] == 1
            assert [row["run_id"] for row in group["drilldown"]["search_runs"]] == [second_run["run_id"]]
            assert {row["criteria"]["campaign_configuration"]["configuration_version"]
                    for row in group["configurations"]} == {first[2], second[2]}
            assert client.get("/profiles/other/campaign-analytics").json()["campaigns"] == []
    finally:
        reopened.engine.dispose()
