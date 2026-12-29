"""Scheduled synthetic intake reaches explicit AI review without applying."""
import json
import os
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from services.discovery.scheduler import schedule_due_sources
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration import test_durable_ai_evaluation as durable
from tests.integration.test_mj_req_155_connected_pipeline import SYNTHETIC_PAYLOAD
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


class PipelineReviewTests(unittest.TestCase):
    new_client = durable.DurableAIEvaluationTests.new_client
    run_worker = durable.DurableAIEvaluationTests.run_worker

    def setUp(self):
        durable.DurableAIEvaluationTests.setUp(self)
        source = configure_source(self.store, "pipeline-synthetic", provider="remotive", jitter_seconds=0)
        save_search_profile(self.store, {
            "id": "pipeline-search", "profile_id": "fixture", "name": "Pipeline",
            "enabled": True, "include_titles": ["Engineer"], "source_ids": [source],
            "scheduler": {"enabled": True, "interval_seconds": 300},
        })
        tick = schedule_due_sources(self.store)
        self.parent = tick["saved_searches"]["scheduled"][0]["operation_id"]
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=SYNTHETIC_PAYLOAD))
        def collect(*args, **kwargs):
            return collect_source(*args, **kwargs, transport=transport)
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.url, "MJOBS_OPERATION_MODE": "PERSONAL"}), \
                patch("workers.tasks.collect_source", collect):
            result = execute_operation(self.parent)
        self.assertEqual(result["status"], "COMPLETED", result)
        verify_discovered_jobs(self.store)
        self.route = f"/profiles/fixture/pipeline/{self.parent}"

    def test_discovery_preview_rules_explicit_evaluation_and_restart(self):
        rules = {"MJOBS_APPLICATION_RULES_ENABLED": "true", "MJOBS_APPLICATION_RULES_JSON": json.dumps([
            {"id": "score", "field": "match_score", "op": "gte", "value": 100}])}
        with patch.dict(os.environ, rules):
            response = self.client.get(self.route + "/review")
        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        self.assertTrue(preview["candidates"])
        self.assertTrue(all(row["review_required"] for row in preview["candidates"]))
        self.assertTrue(all(row["rules_allowed"] for row in preview["candidates"]))
        self.assertEqual(preview["shortlist_job_ids"], [row["job_id"] for row in preview["candidates"]])
        self.assertFalse(preview["external_submission_enabled"])
        self.assertEqual(self.calls, [])
        payload = {"request_id": "pipeline-explicit-review-156",
                   "preview_fingerprint": preview["ai_preview"]["fingerprint"]}
        queued = self.client.post(self.route + "/evaluate", json=payload)
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        self.store.engine.dispose()
        replay = self.new_client().post(self.route + "/evaluate", json=payload)
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()["operation_id"], operation_id)
        self.assertTrue(replay.json()["replayed"])
        linked = self.client.get(self.route + "/review").json()["evaluations"]
        self.assertEqual(len(linked), 1)
        self.assertEqual(linked[0]["operation_id"], operation_id)
        self.assertEqual(self.run_worker(operation_id)["status"], "COMPLETED")
        self.assertTrue(self.calls)
        with self.store.engine.connect() as connection:
            self.assertEqual(list(connection.execute(select(m.applications.c.id))), [])
        history = self.client.get("/profiles/fixture/ai-cost-plan/evaluations").json()["runs"]
        self.assertEqual(history[0]["run_id"], operation_id)
        job_id = preview["shortlist_job_ids"][0]
        reviewed = self.client.post(
            f"/profiles/fixture/ai-cost-plan/evaluations/{operation_id}/review-documents",
            json={"job_ids": [job_id]})
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        prepared = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": job_id,
            "ai_evaluation_run_id": operation_id, "request_id": "pipeline-reviewed-documents-156"})
        self.assertEqual(prepared.status_code, 202, prepared.text)
        with patch.dict(os.environ, MJOBS_OUTPUT_DIR=str(self.root)):
            result = self.run_worker(prepared.json()["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.store.applications("fixture")[0]["state"], "PREPARED")
        self.assertEqual(self.store.count("documents"), 2)
        self.store.engine.dispose()
        analytics = self.client.get("/analytics/source-attribution?profile_id=fixture")
        self.assertEqual(analytics.status_code, 200, analytics.text)
        row = next(row for row in analytics.json()["jobs"] if row["job_id"] == job_id)
        self.assertEqual(row["application_source"]["application_state"], "PREPARED")
        self.assertEqual(row["first_discovered"]["source"], "pipeline-synthetic")

    def test_stale_preview_foreign_parent_and_unfinished_parent_are_refused(self):
        payload = {"request_id": "pipeline-stale-review-156", "preview_fingerprint": "0" * 64}
        result = self.client.post(self.route + "/evaluate", json=payload)
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(result.json()["detail"]["code"], "AI_EVALUATION_PREVIEW_CHANGED")
        self.assertEqual(self.client.get(
            f"/profiles/other/pipeline/{self.parent}/review").status_code, 404)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == self.parent).values(state="RUNNING"))
        self.assertEqual(self.client.get(self.route + "/review").status_code, 409)
        self.assertEqual(self.calls, [])

    def test_denied_rules_and_disabled_ai_do_not_create_application_or_evaluation(self):
        with patch.dict(os.environ, {"MJOBS_APPLICATION_RULES_ENABLED": "true",
                                    "MJOBS_APPLICATION_RULES_JSON": "invalid"}):
            result = self.client.get(self.route + "/review")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(all(row["rules_allowed"] is False for row in result.json()["candidates"]))
        self.assertEqual(result.json()["shortlist_job_ids"], [])
        profile = self.store.profile("fixture")
        profile["preferences"]["automation_switches"]["ai_processing_enabled"] = False
        self.store.save_profile(profile)
        denied = self.client.post(self.route + "/evaluate", json={
            "request_id": "pipeline-disabled-review-156",
            "preview_fingerprint": result.json()["ai_preview"]["fingerprint"]})
        self.assertEqual(denied.status_code, 409, denied.text)
        self.assertEqual(self.calls, [])

    def test_profile_rules_override_deployment_rules_in_review(self):
        profile = self.store.profile("fixture")
        profile["preferences"]["application_rules"] = {
            "enabled": True,
            "rules": [{"id": "deny", "field": "match_score", "op": "gte", "value": 101}],
        }
        self.store.save_profile(profile, expected_version=profile["version"])
        with patch.dict(os.environ, {
            "MJOBS_APPLICATION_RULES_ENABLED": "true",
            "MJOBS_APPLICATION_RULES_JSON": json.dumps([
                {"id": "allow", "field": "match_score", "op": "gte", "value": 0}]),
        }):
            response = self.client.get(self.route + "/review")
        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        self.assertTrue(preview["candidates"])
        self.assertTrue(all(row["rules_allowed"] is False for row in preview["candidates"]))
        self.assertEqual(preview["shortlist_job_ids"], [])
        self.assertFalse(preview["external_submission_enabled"])
        self.assertEqual(self.calls, [])
