"""Read back a scheduled worker's immutable match capture through analytics."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from services.matching import saved_search_results as saved_results
from services.matching.saved_search_results import read_latest_captured_results
from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


def test_scheduled_worker_matches_reconcile_with_analytics_after_reopen(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'campaign-matches.db').as_posix()}"
    profile_id = PROFILE["id"]
    campaign_id = "campaign-match-readback"
    mock_origin = "http://127.0.0.1:1"
    redis_url = "redis://127.0.0.1:1/0"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("MJOBS_MOCK_ORIGIN", mock_origin)
    monkeypatch.setenv("MJOBS_REDIS_URL", redis_url)

    def respond(request):
        assert (request.method, request.url.host, request.url.path) == (
            "GET", "remotive.com", "/api/remote-jobs",
        )
        return httpx.Response(200, json=RAW_REMOTIVE_PAYLOAD)

    store = Store(url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        store.save_profile({**deepcopy(PROFILE), "id": "other", "email": "other@example.test"})
        source_id = configure_source(store, "default", provider="remotive", jitter_seconds=0)
        save_search_profile(store, {
            "id": campaign_id, "profile_id": profile_id, "name": "Engineering campaign",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "source_ids": [source_id], "scheduler": {"enabled": True, "interval_seconds": 300},
            "campaign_configuration": {"automation_policy": {"allow_scheduled_discovery": True}},
        })
        scheduled, = schedule_due_search_profiles(store, datetime.now(timezone.utc))["scheduled"]
        operation_id = scheduled["operation_id"]
        with patch("services.discovery.sources.http_client.SourceTransport",
                   return_value=httpx.MockTransport(respond)):
            result = execute_operation(operation_id)
            assert result["status"] == "COMPLETED", result
            assert execute_operation(operation_id)["status"] == "ALREADY_CLAIMED_OR_CAPACITY"

        with store.engine.connect() as connection:
            scored = connection.execute(select(
                m.jobs.c.title, m.matches.c.job_id, m.matches.c.score,
            ).join(m.matches, m.jobs.c.id == m.matches.c.job_id).where(
                m.matches.c.profile_id == profile_id,
            )).all()
        by_title = {title: (job_id, score) for title, job_id, score in scored}
        assert len(scored) == 2
        assert set(by_title) == {"Senior Python Engineer", "Frontend Engineer"}
        strong_id, strong_score = by_title["Senior Python Engineer"]
        _, weak_score = by_title["Frontend Engineer"]
        assert weak_score < 75 <= strong_score
    finally:
        store.engine.dispose()

    reopened = Store(url)
    try:
        run_id = f"{operation_id}:1"
        capture = read_latest_captured_results(reopened, profile_id, campaign_id)
        assert capture is not None
        assert capture["request_id"] == identity("campaign-match-run", run_id)
        assert capture["sequence"] == 1
        assert capture["result_count"] == len(scored)
        assert {(row["job_id"], row["score"]) for row in capture["results"]} == set(by_title.values())
        evaluated_at = datetime.fromisoformat(capture["evaluated_at"])

        app = create_app(reopened, mock_origin, tmp_path, redis_url, operation_mode="FIXTURE")
        with TestClient(app) as client:
            path = f"/profiles/{profile_id}/campaign-analytics"
            response = client.get(path)
            assert response.status_code == 200, response.text
            report, = response.json()["campaigns"]
            assert (report["campaign_id"], report["source"]) == (campaign_id, source_id)
            assert report["attribution_coverage"] == "DISCOVERY_AND_FUNNEL"
            sizes = report["sample_sizes"]
            assert sizes["search_runs"] == sizes["runs_with_new_job_counts"] == sizes["match_batches"] == 1
            assert sizes["runs_missing_new_job_counts"] == 0
            assert sizes["match_results"] == report["discovered_jobs"] == capture["result_count"]
            assert report["qualified_matches"] == 1
            drilldown = report["drilldown"]
            run, = drilldown["search_runs"]
            assert run["run_id"] == run_id
            assert drilldown["qualified_matches"] == [{
                "job_id": strong_id, "score": strong_score,
                "evaluated_at": evaluated_at.isoformat(timespec="microseconds"),
            }]

            assert evaluated_at < datetime.fromisoformat(run["finished_at"])
            response = client.get(path, params={"start_at": run["finished_at"]})
            assert response.status_code == 200, response.text
            discovery_only, = response.json()["campaigns"]
            assert discovery_only["drilldown"]["search_runs"] == [run]
            assert discovery_only["sample_sizes"]["match_batches"] == 0
            assert discovery_only["sample_sizes"]["match_results"] == 0
            assert discovery_only["qualified_matches"] is None
            assert discovery_only["drilldown"]["qualified_matches"] == []

            other = client.get("/profiles/other/campaign-analytics")
            assert other.status_code == 200, other.text
            assert other.json()["campaigns"] == []
    finally:
        reopened.engine.dispose()


def test_second_scheduled_capture_at_same_instant_is_refused_without_reattribution(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'campaign-matches-same-instant.db').as_posix()}"
    profile_id = PROFILE["id"]
    campaign_id = "campaign-match-same-instant"
    mock_origin = "http://127.0.0.1:1"
    redis_url = "redis://127.0.0.1:1/0"
    pinned_instant = "2026-06-01T12:00:00.000000Z"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("MJOBS_MOCK_ORIGIN", mock_origin)
    monkeypatch.setenv("MJOBS_REDIS_URL", redis_url)

    def respond(request):
        assert (request.method, request.url.host, request.url.path) == (
            "GET", "remotive.com", "/api/remote-jobs",
        )
        return httpx.Response(200, json=RAW_REMOTIVE_PAYLOAD)

    store = Store(url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        store.save_profile({**deepcopy(PROFILE), "id": "other", "email": "other@example.test"})
        source_id = configure_source(store, "default", provider="remotive", jitter_seconds=0)
        save_search_profile(store, {
            "id": campaign_id, "profile_id": profile_id, "name": "Same-instant campaign",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "source_ids": [source_id], "scheduler": {"enabled": True, "interval_seconds": 300},
            "campaign_configuration": {"automation_policy": {"allow_scheduled_discovery": True}},
        })
        now = datetime.now(timezone.utc)
        real_persist = saved_results.persist_captured_results
        persist_outcomes = []

        def delegating_persist(*args, **kwargs):
            # Invoke the real persistence path and rethrow its real refusal unchanged.
            try:
                outcome = real_persist(*args, **kwargs)
            except ValueError as failure:
                persist_outcomes.append(str(failure))
                raise
            persist_outcomes.append("ACCEPTED")
            return outcome

        first, = schedule_due_search_profiles(store, now)["scheduled"]
        first_operation_id = first["operation_id"]
        with patch("services.discovery.matching._evaluation_time", return_value=pinned_instant), \
                patch("services.matching.saved_search_results.persist_captured_results",
                      side_effect=delegating_persist), \
                patch("services.discovery.sources.http_client.SourceTransport",
                      return_value=httpx.MockTransport(respond)):
            first_result = execute_operation(first_operation_id)
            assert first_result["status"] == "COMPLETED", first_result
            assert persist_outcomes == ["ACCEPTED"], persist_outcomes
            # Clear the cooldown on the exact fixture source only; no other source row changes.
            with store.engine.begin() as connection:
                cleared = connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == source_id).values(last_attempt=None)).rowcount
            assert cleared == 1, cleared
            second, = schedule_due_search_profiles(
                store, now + timedelta(seconds=600))["scheduled"]
            second_operation_id = second["operation_id"]
            assert second_operation_id != first_operation_id
            second_result = execute_operation(second_operation_id)
            assert second_result["status"] == "COMPLETED", second_result
            assert persist_outcomes == [
                "ACCEPTED", "SEARCH_MATCH_EVALUATION_NOT_NEWER",
            ], persist_outcomes
    finally:
        store.engine.dispose()

    reopened = Store(url)
    try:
        first_run_id = f"{first_operation_id}:1"
        second_run_id = f"{second_operation_id}:1"
        with reopened.engine.connect() as connection:
            snapshots = connection.execute(select(
                m.selected_search_match_snapshots.c.request_id,
                m.selected_search_match_snapshots.c.sequence,
                m.selected_search_match_snapshots.c.evaluated_at,
            ).where(
                m.selected_search_match_snapshots.c.profile_id == profile_id,
                m.selected_search_match_snapshots.c.search_profile_id == campaign_id,
            )).all()
        assert len(snapshots) == 1, snapshots
        request_id, sequence, evaluated_at = snapshots[0]
        assert request_id == identity("campaign-match-run", first_run_id)
        assert request_id != identity("campaign-match-run", second_run_id)
        assert sequence == 1
        assert datetime.fromisoformat(evaluated_at) == datetime.fromisoformat(pinned_instant)
        with reopened.engine.connect() as connection:
            persisted_operations = connection.execute(select(m.operations.c.id).where(
                m.operations.c.id.in_([first_operation_id, second_operation_id]))).scalars().all()
        assert sorted(persisted_operations) == sorted([first_operation_id, second_operation_id])

        # After the second scheduled run, the first capture's job-input hashes no longer match the
        # persisted job rows (the specific changed column is not isolated here). The post-reopen
        # read must fail closed with the stale-input refusal, not return the capture.
        with pytest.raises(ValueError, match=r"^SEARCH_MATCH_JOB_INPUTS_STALE$"):
            read_latest_captured_results(reopened, profile_id, campaign_id)

        app = create_app(reopened, mock_origin, tmp_path, redis_url, operation_mode="FIXTURE")
        with TestClient(app) as client:
            response = client.get(f"/profiles/{profile_id}/campaign-analytics")
            assert response.status_code == 200, response.text
            report, = response.json()["campaigns"]
            assert (report["campaign_id"], report["source"]) == (campaign_id, source_id)
            sizes = report["sample_sizes"]
            assert sizes["search_runs"] == 2
            assert sizes["match_batches"] == 1
            run_ids = {run["run_id"] for run in report["drilldown"]["search_runs"]}
            assert run_ids == {first_run_id, second_run_id}
    finally:
        reopened.engine.dispose()
