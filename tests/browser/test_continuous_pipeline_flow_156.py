"""Single continuous-pipeline flow test against local fake hiring systems (#156).

Exercises one connected flow with external submission OFF and all review
safeguards intact:
  DISCOVER -> review (AI preview + rules + shortlist) -> evaluate ->
  company confirm + review-documents + PREPARE -> per-application answer review ->
  form fill + validation (DRY_RUN) -> explicit mock confirmation (CONFIRMED) ->
  durable tracking (MOCK_CONFIRMATION + explicit USER_REPORTED) ->
  flow readback, store reopen, analytics, and profile isolation.
"""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.ai.consumer import AIJobEvaluation
from services.applications.attempt_history import read_attempt_history
from services.discovery.pipeline_execution import (
    CONFIRMATION_PHASES,
    FORM_FILL_PHASES,
    VALIDATION_PHASES,
)
from tests.answer_review_fixtures import (
    profile_with_exact_country_marked_ordinary,
    fixture_approvals,
)
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation


class ContinuousPipelineFlowBrowserTests(unittest.TestCase):
    def test_continuous_pipeline_discovery_to_tracking_and_analytics(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-flow-156-") as temp_dir, \
                fixture_server() as mock_origin:
            root = Path(temp_dir)
            db_url = f"sqlite:///{(root / 'pipeline.db').as_posix()}"
            store = Store(db_url)
            client = None
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")

                profile = deepcopy(PROFILE)
                profile["preferences"] = {
                    **(profile.get("preferences") or {}),
                    "automation_switches": {
                        "discovery_enabled": True,
                        "company_discovery_enabled": True,
                        "ai_processing_enabled": True,
                        "document_generation_enabled": True,
                        "application_prep_enabled": True,
                        "auto_submit_enabled": False,
                    },
                }
                profile_with_exact_country_marked_ordinary(store, profile)
                store.save_profile({**deepcopy(profile), "id": "other", "email": "other@example.test"})
                store.save_ai_task_settings(
                    "fixture", {"job_scoring": {"provider": "ollama", "model": "fixture"}}
                )

                app = create_app(
                    store, mock_origin, root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE"
                )
                client = TestClient(app)
                self._run_flow(store, client, mock_origin, root, db_url)
            finally:
                if client is not None:
                    client.close()
                store.engine.dispose()

    def _run_flow(self, store, client, mock_origin, root, db_url):
        if True:

            calls = []

            class FakeRouter:
                def __init__(self, configuration):
                    pass

                def generate_structured(self, **kwargs):
                    calls.append(kwargs)
                    return AIJobEvaluation(category="STRONG", rationale="Synthetic continuous-flow check.")

            worker_env = {
                "MJOBS_DATABASE_URL": db_url,
                "MJOBS_OUTPUT_DIR": str(root),
                "MJOBS_MOCK_ORIGIN": mock_origin,
                "MJOBS_OPERATION_MODE": "FIXTURE",
            }

            def counts():
                return httpx.get(mock_origin + "/_test/request-counts", trust_env=False).json()

            # 1. Discovery against local fake hiring system.
            discover_op = enqueue_operation(
                store,
                "DISCOVER",
                "fixture",
                {"profile_id": "fixture", "request_id": "flow-156-discover-0001"},
            )
            with patch.dict(os.environ, worker_env):
                discovered = execute_operation(discover_op)
            self.assertEqual(discovered["status"], "COMPLETED", discovered)

            # 2. Review preview (AI preview + rules + shortlist), never creates apps.
            review_res = client.get(f"/profiles/fixture/pipeline/{discover_op}/review")
            self.assertEqual(review_res.status_code, 200, review_res.text)
            review = review_res.json()
            self.assertTrue(review["candidates"])
            self.assertTrue(all(row["review_required"] for row in review["candidates"]))
            self.assertEqual(review["documents_created"], 0)
            self.assertFalse(review["external_submission_enabled"])
            self.assertEqual(calls, [])

            # 3. Stale fingerprint refused; explicit evaluation runs once.
            stale = client.post(
                f"/profiles/fixture/pipeline/{discover_op}/evaluate",
                json={"request_id": "flow-156-eval-stale-0001", "preview_fingerprint": "0" * 64},
            )
            self.assertEqual(stale.status_code, 409, stale.text)
            eval_res = client.post(
                f"/profiles/fixture/pipeline/{discover_op}/evaluate",
                json={
                    "request_id": "flow-156-eval-valid-0001",
                    "preview_fingerprint": review["ai_preview"]["fingerprint"],
                },
            )
            self.assertEqual(eval_res.status_code, 202, eval_res.text)
            eval_op = eval_res.json()["operation_id"]
            with patch.dict(os.environ, worker_env), \
                    patch("services.ai.durable_evaluation.AITaskRouter", FakeRouter):
                evaluated = execute_operation(eval_op)
            self.assertEqual(evaluated["status"], "COMPLETED", evaluated)
            self.assertTrue(calls)
            self.assertEqual(store.count("applications"), 0)

            # 4. Reviewed preparation for the discovered mock-ats job B.
            job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
            reviewed_docs = client.post(
                f"/profiles/fixture/ai-cost-plan/evaluations/{eval_op}/review-documents",
                json={"job_ids": [job["id"]]},
            )
            self.assertEqual(reviewed_docs.status_code, 200, reviewed_docs.text)
            confirmed_company = client.post(
                f"/profiles/fixture/jobs/{job['id']}/fixture-company-identity",
                json={"confirmed_company_name": job["company"]},
            )
            self.assertEqual(confirmed_company.status_code, 200, confirmed_company.text)
            prepare_res = client.post(
                "/applications",
                json={
                    "profile_id": "fixture",
                    "job_id": job["id"],
                    "ai_evaluation_run_id": eval_op,
                    "request_id": "flow-156-prepare-0001",
                },
            )
            self.assertEqual(prepare_res.status_code, 202, prepare_res.text)
            app_id = prepare_res.json()["application_id"]
            with patch.dict(os.environ, worker_env):
                prepared = execute_operation(prepare_res.json()["operation_id"])
            self.assertEqual(prepared["status"], "COMPLETED", prepared)
            self.assertEqual(store.application(app_id)["state"], "PREPARED")
            from services.applications.mock_adapter import apply_mock

            # 5. Unconfirmed mock submission is refused before queueing.
            refused = client.post(
                f"/profiles/fixture/pipeline/{discover_op}/applications/{app_id}/mock-run",
                json={
                    "request_id": "flow-156-submit-refused-0001",
                    "submit": True,
                    "confirm_mock_submission": False,
                },
            )
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(refused.json()["detail"]["code"], "PIPELINE_MOCK_CONFIRMATION_REQUIRED")
            self.assertEqual(counts()["submit"], 0)

            # 6. Form fill + validation (DRY_RUN) through the continuous pipeline.
            dry_res = client.post(
                f"/profiles/fixture/pipeline/{discover_op}/applications/{app_id}/mock-run",
                json={"request_id": "flow-156-dry-run-0001", "submit": False},
            )
            self.assertEqual(dry_res.status_code, 202, dry_res.text)
            self.assertFalse(dry_res.json()["external_submission_enabled"])
            with patch.dict(os.environ, worker_env):
                dry_done = execute_operation(dry_res.json()["operation_id"])
            self.assertEqual(dry_done["status"], "BLOCKED", dry_done)
            self.assertEqual(dry_done["error_category"], "REVIEW_REQUIRED")
            self.assertEqual(store.application(app_id)["state"], "REVIEW_REQUIRED")
            self.assertEqual(counts()["submit"], 0)
            apply_mock(store, app_id, mock_origin, root, submit=False,
                       owner_approval=fixture_approvals(store, app_id, mock_origin, submit=False))
            dry_app_res = client.get(f"/profiles/fixture/applications/{app_id}")
            self.assertEqual(dry_app_res.status_code, 200, dry_app_res.text)
            dry_app = dry_app_res.json()
            self.assertEqual(dry_app["state"], "DRY_RUN_COMPLETE")
            self.assertEqual(dry_app["question_preflight"]["result"], "PASS")
            self.assertEqual(counts()["submit"], 0)

            # 7. Explicit mock confirmation through the continuous pipeline.
            submit_res = client.post(
                f"/profiles/fixture/pipeline/{discover_op}/applications/{app_id}/mock-run",
                json={
                    "request_id": "flow-156-mock-submit-0001",
                    "submit": True,
                    "confirm_mock_submission": True,
                },
            )
            self.assertEqual(submit_res.status_code, 202, submit_res.text)
            self.assertFalse(submit_res.json()["external_submission_enabled"])
            with patch.dict(os.environ, worker_env):
                submit_done = execute_operation(submit_res.json()["operation_id"])
            self.assertEqual(submit_done["status"], "BLOCKED", submit_done)
            self.assertEqual(submit_done["error_category"], "REVIEW_REQUIRED")
            self.assertEqual(store.application(app_id)["state"], "REVIEW_REQUIRED")
            self.assertEqual(counts()["submit"], 0)
            apply_mock(store, app_id, mock_origin, root, submit=True,
                       owner_approval=fixture_approvals(store, app_id, mock_origin, submit=True))
            self.assertEqual(counts()["submit"], 1)

            confirmed_app = store.application(app_id)
            self.assertEqual(confirmed_app["state"], "CONFIRMED")
            self.assertEqual(confirmed_app["confirmation"]["submission_count"], 1)
            attempts = read_attempt_history(store, "fixture", app_id)["attempts"]
            dry_attempt = next(item for item in attempts if item["mode"] == "DRY_RUN")
            for phase in (*FORM_FILL_PHASES, *VALIDATION_PHASES):
                self.assertIn(f"{phase}:COMPLETED", dry_attempt["steps"])
            self.assertIsNone(dry_attempt["confirmation"])
            submitted_attempt = next(item for item in attempts if item["mode"] == "MOCK_SUBMISSION")
            for phase in (*FORM_FILL_PHASES, *VALIDATION_PHASES, *CONFIRMATION_PHASES):
                self.assertIn(f"{phase}:COMPLETED", submitted_attempt["steps"])

            # 8. Durable tracking without fabricating USER_REPORTED attribution.
            forged = client.post(
                f"/profiles/fixture/pipeline/{discover_op}/applications/{app_id}/track",
                json={
                    "request_id": "flow-156-track-forged-0001",
                    "status": "APPLIED",
                    "user_reported": False,
                },
            )
            self.assertEqual(forged.status_code, 409, forged.text)
            track_mock = client.post(
                f"/profiles/fixture/pipeline/{discover_op}/applications/{app_id}/track",
                json={"request_id": "flow-156-track-mock-0001"},
            )
            self.assertEqual(track_mock.status_code, 200, track_mock.text)
            self.assertEqual(track_mock.json()["pipeline_tracking_attribution"], "MOCK_CONFIRMATION")
            self.assertIsNone(track_mock.json()["tracking"]["status"])
            self.assertFalse(track_mock.json()["external_submission_enabled"])

            track_user = client.post(
                f"/profiles/fixture/pipeline/{discover_op}/applications/{app_id}/track",
                json={
                    "request_id": "flow-156-track-user-0001",
                    "status": "APPLIED",
                    "user_reported": True,
                },
            )
            self.assertEqual(track_user.status_code, 200, track_user.text)
            self.assertEqual(track_user.json()["tracking"]["status"], "APPLIED")
            self.assertEqual(track_user.json()["tracking"]["attribution"], "USER_REPORTED")

            # 9. Reopen DB, inspect connected flow projection, analytics, and isolation.
            store.engine.dispose()
            flow_res = client.get(f"/profiles/fixture/pipeline/{discover_op}/flow")
            self.assertEqual(flow_res.status_code, 200, flow_res.text)
            flow = flow_res.json()
            self.assertFalse(flow["external_submission_enabled"])
            self.assertEqual(
                flow["stage_status"],
                {
                    "discovery": True,
                    "evaluation": True,
                    "preparation": True,
                    # The queue did not perform either immediate owner attempt.
                    "form_fill": False,
                    "validation": False,
                    "confirmation": False,
                    "tracking": True,
                },
            )
            self.assertEqual(
                flow["confirmations"][0]["confirmation_reference"],
                confirmed_app["confirmation"]["reference_number"],
            )
            self.assertEqual(len(flow["mock_runs"]), 2)
            self.assertEqual(
                [item["mode"] for item in flow["mock_runs"]],
                ["DRY_RUN", "MOCK_SUBMISSION"],
            )
            self.assertFalse(flow["mock_runs"][0]["form_fill_completed"])
            self.assertFalse(flow["mock_runs"][0]["validation_completed"])
            self.assertFalse(flow["mock_runs"][0]["confirmation_verified"])
            self.assertFalse(flow["mock_runs"][1]["form_fill_completed"])
            self.assertFalse(flow["mock_runs"][1]["validation_completed"])
            self.assertFalse(flow["mock_runs"][1]["confirmation_verified"])
            analytics = client.get("/profiles/fixture/analytics?days=90")
            self.assertEqual(analytics.status_code, 200, analytics.text)
            self.assertEqual(analytics.json()["applications"]["total"], 1)
            self.assertEqual(analytics.json()["ats_success_rate"]["value"], 100.0)
            self.assertEqual(
                client.get(f"/profiles/other/pipeline/{discover_op}/flow").status_code, 404
            )
            self.assertEqual(counts()["submit"], 1)


if __name__ == "__main__":
    unittest.main()
