"""Bounded public-flow evidence for the MJ-REQ-299 product outcome."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.attempt_history import read_attempt_history
from services.company_discovery.monitoring import source_version
from services.discovery.scheduler import scheduler_tick
from services.runtime_health import SCHEDULER_HEARTBEAT_KEY
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company
from workers.tasks import execute_operation
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


def _json(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def _execute(store, root, origin, operation_id):
    with patch.dict(os.environ, {
        "MJOBS_DATABASE_URL": store.url,
        "MJOBS_MOCK_ORIGIN": origin,
        "MJOBS_OUTPUT_DIR": str(root),
        "MJOBS_OPERATION_MODE": "FIXTURE",
    }):
        result = execute_operation(operation_id)
    assert result["status"] == "COMPLETED", result
    return result


def test_public_product_flow_is_truthful_durable_and_idempotent(tmp_path):
    root = Path(tmp_path)
    database_url = f"sqlite:///{(root / 'product-outcome.sqlite').as_posix()}"
    store = Store(database_url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")

    with fixture_server() as origin:
        assert urlsplit(origin).hostname == "127.0.0.1"
        app = create_app(store, origin, root, "redis://127.0.0.1:1/0",
                         operation_mode="FIXTURE")
        with TestClient(app) as client:
            empty_profile = {**deepcopy(PROFILE), "facts": [], "answers": []}
            imported = _json(client.put("/profiles", json=empty_profile))

            uploaded = _json(client.post(
                "/profiles/fixture/resumes",
                content=(
                    b"Example Applicant\nSkills\nPython, SQL\nExperience\n"
                    b"Maintained synthetic Python and SQL services for a test environment."
                ),
                headers={"X-Filename": "product-outcome.txt", "Content-Type": "text/plain"},
            ), 201)
            extract_path = f"/profiles/fixture/resumes/{uploaded['id']}/extract"
            extraction = _json(client.post(
                extract_path + "/queued",
                json={"request_id": "product-outcome-extract-0001"},
            ), 202)
            _execute(store, root, origin, extraction["operation_id"])
            extracted = _json(client.get(
                extract_path + "/queued/" + extraction["operation_id"]))["result"]
            assert extracted["status"] == "READY_FOR_REVIEW"
            assert extracted["facts"]
            assert all(not row["verified"] and not row["user_approved"]
                       for row in extracted["facts"])

            pending = _json(client.put("/profiles", json={
                **empty_profile,
                "facts": extracted["facts"],
                "expected_version": imported["version"],
            }))
            pending_read = _json(client.get("/profiles/fixture"))
            assert all(not row["verified"] and not row["user_approved"]
                       for row in pending_read["facts"])

            approved_facts = []
            for fact in extracted["facts"]:
                approved = dict(fact)
                approved.update(verified=True, user_approved=True, confidence=100)
                approved_facts.append(approved)
            approved = _json(client.put("/profiles", json={
                **empty_profile,
                "facts": approved_facts,
                "answers": deepcopy(PROFILE["answers"]),
                "expected_version": pending["version"],
            }))
            approved_profile = _json(client.get("/profiles/fixture"))
            assert approved_profile["version"] == approved["version"]
            assert all(row["verified"] and row["user_approved"]
                       for row in approved_profile["facts"])

            search_payload = {
                "id": "product-outcome-search",
                "profile_id": "fixture",
                "name": "Approved Python roles",
                "enabled": True,
                "include_titles": ["Python Developer", "Data Engineer"],
                "exclude_titles": ["Data Engineer"],
                "required_keywords": ["Python", "SQL"],
                "required_skills": ["Python", "SQL"],
                "remote": "ANY",
                "employment_types": [],
                "source_ids": [],
            }
            assert _json(client.put("/search-profiles", json=search_payload))["id"] == search_payload["id"]

            discovery_payload = {
                "profile_id": "fixture",
                "search_profile_id": search_payload["id"],
                "request_id": "product-outcome-discovery",
            }
            first_discovery = _json(client.post("/discovery", json=discovery_payload), 202)
            duplicate_discovery = _json(client.post("/discovery", json=discovery_payload), 202)
            assert duplicate_discovery["operation_id"] == first_discovery["operation_id"]
            _execute(store, root, origin, first_discovery["operation_id"])
            completed_discovery = _json(client.post("/discovery", json=discovery_payload), 202)
            assert completed_discovery["operation_id"] == first_discovery["operation_id"]
            assert completed_discovery["state"] == "COMPLETED"

            filtered_jobs = _json(client.get("/jobs", params={
                "profile_id": "fixture", "search_profile_id": search_payload["id"],
            }))["jobs"]
            assert [row["title"] for row in filtered_jobs] == ["Python Developer"]
            all_jobs = _json(client.get("/jobs", params={"profile_id": "fixture"}))["jobs"]
            by_requisition = {row["requisition"]: row for row in all_jobs}
            assert set(by_requisition) == {"A", "B"}

            primary = _json(client.get(
                f"/jobs/{by_requisition['A']['id']}", params={"profile_id": "fixture"}))
            primary_repeat = _json(client.get(
                f"/jobs/{by_requisition['A']['id']}", params={"profile_id": "fixture"}))
            employer_only = _json(client.get(
                f"/jobs/{by_requisition['B']['id']}", params={"profile_id": "fixture"}))
            assert len(primary["postings"]) == 3
            assert {row["source_job_id"] for row in primary["postings"]} == {
                "board-A", "board-A-syndicated", "employer-A",
            }
            assert len(employer_only["postings"]) == 1
            assert {row["source_job_id"] for row in employer_only["postings"]} == {"employer-B"}
            assert primary_repeat["match"] == primary["match"]
            assert primary["match"]["score"] == 100
            assert {
                row["skill"]: row["strength"]
                for row in primary["match"]["components"]["requirements"]
            } == {"Python": "REQUIRED", "SQL": "REQUIRED"}

            routes = _json(client.get(f"/jobs/{primary['id']}/routes",
                                      params={"profile_id": "fixture"}))
            verified_routes = [
                option["preferred_route"] for option in routes["selected"]
                if option["preferred_route"]["authority"] == "VERIFIED_ATS"
            ]
            assert any(route["provider"] == "mock-ats" for route in verified_routes)
            assert len(routes["source_records"]) == 3

            company_sources = _json(client.get(
                "/company-sources/view", params={"profile_id": "fixture"}))
            direct = next(row for row in company_sources["company_sources"]
                          if row["provider"] == "mock-ats")
            assert direct["enabled"]
            assert direct["tenant"] == "example"
            monitoring_path = (
                f"/profiles/fixture/company-sources/{direct['id']}/fixture-monitoring"
            )
            with store.engine.connect() as connection:
                direct_record = dict(connection.execute(select(m.company_sources).where(
                    m.company_sources.c.id == direct["id"])).mappings().one())
            monitoring = _json(client.put(monitoring_path, json={
                "source_version": source_version(direct_record),
                "revision": 0,
                "poll_interval": 300,
            }))
            assert monitoring["enabled"] is True
            assert monitoring["external_submission_enabled"] is False

            # Fixture monitoring later re-discovers the original feed postings,
            # so keep their identities and restore them once the letter exists.
            primary_job = next(row for row in store.jobs() if row["id"] == primary["id"])
            with store.engine.connect() as connection:
                original_postings = [dict(row) for row in connection.execute(select(
                    m.postings.c.id, m.postings.c.source, m.postings.c.source_url,
                ).where(m.postings.c.job_id == primary_job["id"])).mappings()]
            verify_job_company(store, primary_job)
            prepare_payload = {
                "profile_id": "fixture",
                "search_profile_id": search_payload["id"],
                "job_id": primary["id"],
                "request_id": "product-outcome-prepare",
            }
            first_prepare = _json(client.post("/applications", json=prepare_payload), 202)
            duplicate_prepare = _json(client.post("/applications", json=prepare_payload), 202)
            assert duplicate_prepare["operation_id"] == first_prepare["operation_id"]
            _execute(store, root, origin, first_prepare["operation_id"])
            completed_prepare = _json(client.post("/applications", json=prepare_payload), 202)
            assert completed_prepare["operation_id"] == first_prepare["operation_id"]
            assert completed_prepare["state"] == "COMPLETED"
            application_id = first_prepare["application_id"]
            with store.engine.begin() as connection:
                for posting in original_postings:
                    connection.execute(update(m.postings).where(
                        m.postings.c.id == posting["id"],
                    ).values(source=posting["source"], source_url=posting["source_url"]))

            documents = _json(client.get(
                f"/profiles/fixture/applications/{application_id}/documents"))["documents"]
            assert {row["kind"] for row in documents} == {"resume", "cover-letter"}
            for document in documents:
                assert document["preview_error"] is None
                assert "Python" in document["preview_text"]
                assert "Kubernetes" not in document["preview_text"]
                downloaded = client.get(f"/profiles/fixture/documents/{document['id']}/txt")
                assert downloaded.status_code == 200, downloaded.text
                assert "Python" in downloaded.text
                assert "Kubernetes" not in downloaded.text

            run_payload = {"submit": False, "request_id": "product-outcome-dry-run"}
            record_mock_slot_reviews(store, application_id, origin)
            run_path = f"/profiles/fixture/applications/{application_id}/mock-run"
            first_run = _json(client.post(run_path, json=run_payload), 202)
            duplicate_run = _json(client.post(run_path, json=run_payload), 202)
            assert duplicate_run["operation_id"] == first_run["operation_id"]
            assert duplicate_run["replayed"] is True
            _execute(store, root, origin, first_run["operation_id"])
            completed_run = _json(client.post(run_path, json=run_payload), 202)
            assert completed_run["operation_id"] == first_run["operation_id"]
            assert completed_run["state"] == "COMPLETED"
            assert completed_run["replayed"] is True

            request_readback = _json(client.get(
                f"/profiles/fixture/applications/{application_id}/mock-runs/"
                + run_payload["request_id"]))
            assert request_readback["state"] == "COMPLETED"
            assert request_readback["replayed"] is True
            assert request_readback["external_submission_enabled"] is False
            application_before = _json(client.get(
                f"/profiles/fixture/applications/{application_id}"))
            assert application_before["state"] == "DRY_RUN_COMPLETE"
            assert application_before["confirmation"] is None
            attempts_before = read_attempt_history(store, "fixture", application_id)
            assert attempts_before["external_submission_enabled"] is False
            assert len(attempts_before["attempts"]) == 1
            assert attempts_before["attempts"][0]["mode"] == "DRY_RUN"
            counts = httpx.get(origin + "/_test/request-counts", timeout=5, trust_env=False).json()
            assert counts["submit"] == 0

            durable_before = {
                "profile": approved_profile,
                "search": _json(client.get("/search-profiles/" + search_payload["id"])),
                "job": primary,
                "application": application_before,
                "documents": documents,
                "attempts": attempts_before,
                "counts": {
                    "canonical_jobs": store.count("canonical_jobs"),
                    "job_postings": store.count("job_postings"),
                    "applications": store.count("applications"),
                    "application_attempts": store.count("application_attempts"),
                },
            }

        store.engine.dispose()
        reopened = Store(database_url)
        reopened.migrate()
        try:
            app = create_app(reopened, origin, root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            with TestClient(app) as client:
                assert _json(client.get("/profiles/fixture")) == durable_before["profile"]
                assert _json(client.get("/search-profiles/" + search_payload["id"])) == durable_before["search"]
                job_detail = _json(client.get(
                    f"/jobs/{primary['id']}", params={"profile_id": "fixture"}))
                expected_job = dict(durable_before["job"])
                assert expected_job.pop("application") is None
                assert expected_job.pop("applications") == []
                # #189 (MJ-REQ-188) links the job to its application after the snapshot.
                assert job_detail.pop("application") == {
                    "id": application_id,
                    "profile_id": "fixture",
                    "job_id": primary["id"],
                    "title": "Python Developer",
                    "company": "Example Systems Inc.",
                    "state": "DRY_RUN_COMPLETE",
                    "target": "MOCK",
                    "document_version": 1,
                    "pipeline_status": None,
                    "pipeline_attribution": None,
                }
                # #149 (MJ-REQ-148) lists separately tracked application channels.
                selected_route = next(
                    route for route in primary["routes"]
                    if route["id"] == durable_before["application"]["route_id"]
                )
                assert job_detail.pop("applications") == [{
                    "id": application_id,
                    "profile_id": "fixture",
                    "job_id": primary["id"],
                    "title": "Python Developer",
                    "company": "Example Systems Inc.",
                    "state": "DRY_RUN_COMPLETE",
                    "target": "MOCK",
                    "document_version": 1,
                    "route_id": durable_before["application"]["route_id"],
                    "route_provider": "mock-ats",
                    "application_url": selected_route["url"],
                    "created_at": durable_before["application"]["created_at"],
                    "submitted_at": None,
                    "pipeline_status": None,
                    "pipeline_attribution": None,
                }]
                assert job_detail == expected_job
                assert _json(client.get(
                    f"/profiles/fixture/applications/{application_id}")) == durable_before["application"]
                assert _json(client.get(
                    f"/profiles/fixture/applications/{application_id}/documents"))["documents"] == durable_before["documents"]
                assert read_attempt_history(reopened, "fixture", application_id) == durable_before["attempts"]
                assert {
                    name: reopened.count(name)
                    for name in durable_before["counts"]
                } == durable_before["counts"]

                replay_prepare = _json(client.post("/applications", json=prepare_payload), 202)
                assert replay_prepare["operation_id"] == first_prepare["operation_id"]
                assert replay_prepare["state"] == "COMPLETED"
                replay_run = _json(client.post(run_path, json=run_payload), 202)
                assert replay_run["operation_id"] == first_run["operation_id"]
                assert replay_run["state"] == "COMPLETED"
                assert replay_run["replayed"] is True
                assert reopened.count("applications") == 1
                assert reopened.count("application_attempts") == 1

                # A new store/API process picks up the persisted employer watch,
                # enqueues its due refresh, and completes one local refresh.
                saved_monitor = _json(client.get(monitoring_path))
                assert saved_monitor["revision"] == monitoring["revision"]
                due = datetime.fromisoformat(saved_monitor["next_due"])
                if due.tzinfo is None:
                    due = due.replace(tzinfo=timezone.utc)
                redis = Mock(spec_set=["set"])
                redis.set.return_value = True
                with patch.dict(os.environ, {"MJOBS_MOCK_ORIGIN": origin}):
                    tick = scheduler_tick(reopened, redis, at=due + timedelta(seconds=1))
                scheduled_watches = tick["fixture_company_sources"]["scheduled"]
                refresh = next(row for row in scheduled_watches
                               if row["source_id"] == direct["id"])
                redis.set.assert_called_once()
                assert redis.set.call_args.args[0] == SCHEDULER_HEARTBEAT_KEY
                resumed_monitor = _json(client.get(monitoring_path))
                assert resumed_monitor["status"] == "SCHEDULED"
                assert resumed_monitor["operation_id"] == refresh["operation_id"]
                with reopened.engine.connect() as connection:
                    operation = dict(connection.execute(select(m.operations).where(
                        m.operations.c.id == refresh["operation_id"])).mappings().one())
                assert operation["state"] == "QUEUED"
                assert operation["params"]["fixture_monitoring"] == "direct-company-source-v1"
                assert operation["params"]["fixture_origin"] == origin
                assert operation["params"]["fetch_mode"] == "FIXTURE"

                with reopened.engine.connect() as connection:
                    operation_ids_before_repeat = set(connection.execute(
                        select(m.operations.c.id)).scalars())
                with patch.dict(os.environ, {"MJOBS_MOCK_ORIGIN": origin}):
                    repeated_tick = scheduler_tick(
                        reopened, redis, at=due + timedelta(seconds=2))
                repeated_sources = repeated_tick["fixture_company_sources"]["scheduled"]
                assert all(row["source_id"] != direct["id"] for row in repeated_sources)
                with reopened.engine.connect() as connection:
                    operation_ids_after_repeat = set(connection.execute(
                        select(m.operations.c.id)).scalars())
                assert operation_ids_after_repeat == operation_ids_before_repeat
                assert redis.set.call_count == 2

                with patch.dict(os.environ, {
                    "MJOBS_DATABASE_URL": database_url,
                    "MJOBS_MOCK_ORIGIN": origin,
                    "MJOBS_OUTPUT_DIR": str(root),
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                }):
                    refreshed = execute_operation(refresh["operation_id"])
                assert refreshed["status"] == "COMPLETED", refreshed
                completed_monitor = _json(client.get(monitoring_path))
                assert completed_monitor["status"] == "HEALTHY"
                assert completed_monitor["completed_operation_id"] == refresh["operation_id"]
                assert datetime.fromisoformat(completed_monitor["next_due"]) > due
        finally:
            reopened.engine.dispose()

        # Source metadata now reports a fixed omission count. Do not confuse
        # the public field label with the private data it reports as omitted.
        privacy_checked = deepcopy(durable_before)
        for posting in privacy_checked["job"]["postings"]:
            metadata = posting["source_metadata"]
            count = metadata["omissions"].pop("private_fields")
            assert type(count) is int and count >= 0
            if "PRIVATE_FIELDS_OMITTED" in metadata["reason_codes"]:
                assert count > 0
                metadata["reason_codes"].remove("PRIVATE_FIELDS_OMITTED")
            else:
                assert count == 0
        # Every other field and value still passes the original broad check.
        assert "private" not in json.dumps(privacy_checked, sort_keys=True).casefold()
