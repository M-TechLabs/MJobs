"""Unit tests for continuous-pipeline execution and tracking safeguards (#156)."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.applications.attempt_history import (
    FINISHED,
    STARTED,
    attempt_id_for_request,
    input_fingerprint,
)
from services.applications.run_requests import current_input_snapshot
from services.discovery.pipeline_execution import (
    CONFIRMATION_PHASES,
    FORM_FILL_PHASES,
    VALIDATION_PHASES,
    read_pipeline_flow,
)
from tests.integration.test_spine import PROFILE


class PipelineExecutionSafeguardsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-pipe-exec-156-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'test.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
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
        self.store.save_profile(profile)
        self.store.save_profile({**deepcopy(profile), "id": "other", "email": "other@example.test"})
        self.app_client = TestClient(
            create_app(self.store, "http://127.0.0.1:9", self.root, operation_mode="FIXTURE")
        )
        self.addCleanup(self.app_client.close)

        self.discover_op = "discover-op-156"
        self.job_id = "job-156"
        self.company_id = "company-156"
        self.route_id = "route-156"
        self.app_id = "app-156"
        self.doc_resume = "doc-resume-156"
        self.doc_letter = "doc-letter-156"
        self.profile_version = self.store.profile("fixture")["version"]
        timestamp = now()

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": self.company_id, "name": "Example Systems Inc.", "domain": "http://127.0.0.1:9/company",
            })
            upsert(connection, m.jobs, {
                "id": self.job_id,
                "company_id": self.company_id,
                "requisition": "B",
                "title": "Data Engineer",
                "description": "Python and SQL",
                "skills": ["Python", "SQL"],
                "location": "United States",
                "remote_type": "REMOTE_US",
                "attributes": {"fictional": True, "provider": "mock-ats"},
            })
            upsert(connection, m.routes, {
                "id": self.route_id,
                "job_id": self.job_id,
                "company_id": self.company_id,
                "provider": "mock-ats",
                "tenant": "example",
                "requisition": "B",
                "url": "http://127.0.0.1:9/ats/apply/B",
            })
            upsert(connection, m.postings, {
                "id": "posting-156",
                "job_id": self.job_id,
                "source": "mock-board",
                "source_job_id": "board-B",
                "source_url": "mock-board",
                "application_url": "http://127.0.0.1:9/ats/apply/B",
                "raw": {"id": "B"},
                "fetched_at": timestamp,
            })
            upsert(connection, m.matches, {
                "id": identity(self.job_id, "fixture", self.profile_version),
                "job_id": self.job_id,
                "profile_id": "fixture",
                "profile_version": self.profile_version,
                "score": 90,
                "missing": [],
                "components": {},
            })
            upsert(connection, m.applications, {
                "id": self.app_id,
                "job_id": self.job_id,
                "profile_id": "fixture",
                "profile_version": self.profile_version,
                "route_id": self.route_id,
                "target": "MOCK",
                "state": "PREPARED",
                "document_version": 1,
                "fact_ids": [],
                "trace": [],
                "confirmation": None,
                "created_at": timestamp,
                "submitted_at": None,
            })
            for doc_id, kind in ((self.doc_resume, "resume"), (self.doc_letter, "cover-letter")):
                upsert(connection, m.documents, {
                    "id": doc_id,
                    "application_id": self.app_id,
                    "profile_version": self.profile_version,
                    "kind": kind,
                    "version": 1,
                    "template": "default",
                    "files": {"txt": f"{kind}.txt"},
                    "sha256": {"txt": "a" * 64},
                    "fact_ids": [],
                    "created_at": timestamp,
                })
            upsert(connection, m.operations, {
                "id": self.discover_op,
                "kind": "DISCOVER",
                "entity_id": "fixture",
                "params": {"profile_id": "fixture"},
                "state": "COMPLETED",
                "error": None,
                "updated_at": timestamp,
            })
            upsert(connection, m.audit, {
                "id": "mock-discovery-complete-156",
                "entity_id": "fixture",
                "action": "MOCK_DISCOVERY_COMPLETE",
                "timestamp": timestamp,
                "payload": {"sources": 1, "raw_postings": 1},
            })

    def _mock_run_url(self, profile_id="fixture", op_id=None, app_id=None):
        return f"/profiles/{profile_id}/pipeline/{op_id or self.discover_op}/applications/{app_id or self.app_id}/mock-run"

    def _track_url(self, profile_id="fixture", op_id=None, app_id=None):
        return f"/profiles/{profile_id}/pipeline/{op_id or self.discover_op}/applications/{app_id or self.app_id}/track"

    def test_prepared_application_requires_matching_completed_evaluation_and_source(self):
        def stages():
            return read_pipeline_flow(self.store, "fixture", self.discover_op)["stage_status"]

        evaluation = "reviewed-run-156"
        with self.store.engine.begin() as connection:
            upsert(connection, m.operations, {
                "id": evaluation, "kind": "AI_EVALUATE_QUEUED", "entity_id": "fixture",
                "params": {}, "state": "QUEUED", "error": None, "updated_at": now(),
            })
            self.store._audit(connection, self.discover_op, "PIPELINE_EVALUATION_REQUESTED", {
                "profile_id": "fixture", "operation_id": evaluation,
            })
            self.store._audit(connection, self.app_id, "DOCUMENTS_PREPARED", {
                "preparation_config": {"ai_evaluation_run_id": evaluation},
            })
        self.assertFalse(stages()["preparation"])
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.update().where(
                m.operations.c.id == evaluation).values(state="COMPLETED"))
            connection.execute(m.audit.update().where(
                m.audit.c.action == "DOCUMENTS_PREPARED", m.audit.c.entity_id == self.app_id,
            ).values(payload={"preparation_config": {"ai_evaluation_run_id": "another-run"}}))
        self.assertTrue(stages()["evaluation"])
        self.assertFalse(stages()["preparation"])
        with self.store.engine.begin() as connection:
            self.store._audit(connection, self.app_id, "DOCUMENTS_PREPARED", {
                "preparation_config": {"ai_evaluation_run_id": evaluation},
            })
        self.assertTrue(stages()["preparation"])
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.update().where(
                m.operations.c.id == self.discover_op).values(params={"source_id": "other-board"}))
        self.assertFalse(stages()["preparation"])

    def test_submit_requires_explicit_confirmation_and_keeps_external_off(self):
        denied = self.app_client.post(
            self._mock_run_url(),
            json={"request_id": "pipeline-submit-unconfirmed-0001", "submit": True, "confirm_mock_submission": False},
        )
        self.assertEqual(denied.status_code, 409, denied.text)
        self.assertEqual(denied.json()["detail"]["code"], "PIPELINE_MOCK_CONFIRMATION_REQUIRED")
        with self.store.engine.connect() as connection:
            ops = list(connection.execute(select(m.operations).where(m.operations.c.kind == "APPLY_MOCK")))
        self.assertEqual(ops, [])

    def test_dry_run_queues_once_replays_and_rejects_rebinding_or_stale_fingerprint(self):
        with self.store.engine.connect() as connection:
            app_row = dict(connection.execute(
                select(m.applications).where(m.applications.c.id == self.app_id)
            ).mappings().one())
            fp = input_fingerprint(current_input_snapshot(connection, app_row, submit=False))

        stale = self.app_client.post(
            self._mock_run_url(),
            json={
                "request_id": "pipeline-dry-run-stale-0001",
                "submit": False,
                "expected_input_fingerprint": "0" * 64,
            },
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["detail"]["code"], "APPLICATION_RUN_INPUT_CHANGED")

        queued = self.app_client.post(
            self._mock_run_url(),
            json={
                "request_id": "pipeline-dry-run-valid-0001",
                "submit": False,
                "expected_input_fingerprint": fp,
            },
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        body = queued.json()
        self.assertEqual(body["mode"], "DRY_RUN")
        self.assertFalse(body["replayed"])
        self.assertFalse(body["external_submission_enabled"])

        replay = self.app_client.post(
            self._mock_run_url(),
            json={
                "request_id": "pipeline-dry-run-valid-0001",
                "submit": False,
                "expected_input_fingerprint": fp,
            },
        )
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["operation_id"], body["operation_id"])

        rebound = self.app_client.post(
            self._mock_run_url(),
            json={
                "request_id": "pipeline-dry-run-valid-0001",
                "submit": True,
                "confirm_mock_submission": True,
            },
        )
        self.assertEqual(rebound.status_code, 409, rebound.text)
        self.assertEqual(rebound.json()["detail"]["code"], "PIPELINE_MOCK_RUN_REQUEST_REUSED")

    def test_profile_rules_denial_blocks_execution_and_commits_receipt(self):
        profile = self.store.profile("fixture")
        profile["preferences"]["application_rules"] = {
            "enabled": True,
            "rules": [{"id": "min_score", "field": "match_score", "op": "gte", "value": 95}],
        }
        self.store.save_profile(profile, expected_version=profile["version"])
        with self.store.engine.begin() as connection:
            new_version = self.store.profile("fixture")["version"]
            connection.execute(
                m.applications.update().where(m.applications.c.id == self.app_id).values(profile_version=new_version)
            )
            connection.execute(
                m.matches.update().where(m.matches.c.job_id == self.job_id).values(profile_version=new_version)
            )

        denied = self.app_client.post(
            self._mock_run_url(),
            json={"request_id": "pipeline-rules-denied-0001", "submit": False},
        )
        self.assertEqual(denied.status_code, 409, denied.text)
        with self.store.engine.connect() as connection:
            receipts = list(connection.execute(
                select(m.audit).where(m.audit.c.action == "APPLICATION_RULES_EVALUATED")
            ).mappings())
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["payload"]["decision"], "DENIED")

    def test_tracking_requires_confirmation_and_never_fabricates_user_reported(self):
        unconfirmed = self.app_client.post(
            self._track_url(),
            json={"request_id": "pipeline-track-unconfirmed-0001"},
        )
        self.assertEqual(unconfirmed.status_code, 409, unconfirmed.text)
        self.assertEqual(unconfirmed.json()["detail"]["code"], "PIPELINE_CONFIRMATION_REQUIRED")

        with self.store.engine.begin() as connection:
            connection.execute(
                m.applications.update().where(m.applications.c.id == self.app_id).values(
                    state="CONFIRMED",
                    confirmation={"reference_number": "MOCK-REF-156", "submission_count": 1},
                )
            )

        forged = self.app_client.post(
            self._track_url(),
            json={"request_id": "pipeline-track-forged-0001", "status": "APPLIED", "user_reported": False},
        )
        self.assertEqual(forged.status_code, 409, forged.text)
        self.assertEqual(forged.json()["detail"]["code"], "PIPELINE_TRACKING_USER_CONFIRMATION_REQUIRED")

        mock_tracked = self.app_client.post(
            self._track_url(),
            json={"request_id": "pipeline-track-mock-0001"},
        )
        self.assertEqual(mock_tracked.status_code, 200, mock_tracked.text)
        body = mock_tracked.json()
        self.assertEqual(body["pipeline_tracking_attribution"], "MOCK_CONFIRMATION")
        self.assertEqual(body["pipeline_tracking_status"], "CONFIRMED")
        self.assertIsNone(body["tracking"]["status"])
        self.assertFalse(body["external_submission_enabled"])

        user_tracked = self.app_client.post(
            self._track_url(),
            json={"request_id": "pipeline-track-user-0001", "status": "APPLIED", "user_reported": True},
        )
        self.assertEqual(user_tracked.status_code, 200, user_tracked.text)
        ubody = user_tracked.json()
        self.assertEqual(ubody["pipeline_tracking_attribution"], "USER_REPORTED")
        self.assertEqual(ubody["tracking"]["status"], "APPLIED")
        self.assertEqual(ubody["tracking"]["attribution"], "USER_REPORTED")

    def test_foreign_profile_and_flow_attempt_matching(self):
        self.assertEqual(
            self.app_client.get(f"/profiles/other/pipeline/{self.discover_op}/flow").status_code, 404
        )
        self.assertEqual(
            self.app_client.post(
                self._mock_run_url(profile_id="other"),
                json={"request_id": "pipeline-foreign-mock-0001", "submit": False},
            ).status_code,
            404,
        )
        queued = self.app_client.post(
            self._mock_run_url(),
            json={"request_id": "pipeline-flow-match-0001", "submit": True, "confirm_mock_submission": True},
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        op_id = queued.json()["operation_id"]
        attempt_id = attempt_id_for_request(self.app_id, op_id)
        steps = [f"{phase}:COMPLETED" for phase in (*FORM_FILL_PHASES, *VALIDATION_PHASES, *CONFIRMATION_PHASES)]
        timestamp = now()
        with self.store.engine.begin() as connection:
            upsert(connection, m.attempts, {
                "id": attempt_id,
                "application_id": self.app_id,
                "state": "CONFIRMED",
                "steps": steps,
                "started_at": timestamp,
            })
            upsert(connection, m.audit, {
                "id": identity("application-attempt-event-v1", STARTED, attempt_id),
                "entity_id": self.app_id,
                "action": STARTED,
                "timestamp": timestamp,
                "payload": {"schema_version": 1, "attempt_id": attempt_id, "snapshot": {"mode": "MOCK_SUBMISSION"}},
            })
            upsert(connection, m.audit, {
                "id": identity("application-attempt-event-v1", FINISHED, attempt_id),
                "entity_id": self.app_id,
                "action": FINISHED,
                "timestamp": timestamp,
                "payload": {"finished_at": timestamp, "confirmation": {"reference_number": "MOCK-156"}},
            })
            connection.execute(
                m.applications.update().where(m.applications.c.id == self.app_id).values(
                    state="CONFIRMED",
                    confirmation={"reference_number": "MOCK-156", "submission_count": 1},
                )
            )
        tracked = self.app_client.post(
            self._track_url(),
            json={"request_id": "pipeline-flow-track-0001"},
        )
        self.assertEqual(tracked.status_code, 200, tracked.text)

        flow = read_pipeline_flow(self.store, "fixture", self.discover_op)
        self.assertFalse(flow["external_submission_enabled"])
        self.assertTrue(flow["stage_status"]["discovery"])
        self.assertTrue(flow["stage_status"]["preparation"])
        self.assertTrue(flow["stage_status"]["form_fill"])
        self.assertTrue(flow["stage_status"]["validation"])
        self.assertTrue(flow["stage_status"]["confirmation"])
        self.assertTrue(flow["stage_status"]["tracking"])
        self.assertEqual(flow["mock_runs"][0]["attempt_state"], "CONFIRMED")


if __name__ == "__main__":
    unittest.main()
