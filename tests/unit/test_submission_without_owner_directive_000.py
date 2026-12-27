"""MJ-REQ-000 #1: normal submission boundaries fail closed without consent.

These tests use only synthetic SQLite rows and a fake outbound sender. They
exercise the public route, the worker operation entry and the shared admission
gate. No employer/provider is contacted and no application is submitted.
"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications import submission_admission as admission
from services.applications.configuration import configured_submission_policy
from workers.tasks import execute_operation


PROFILE_ID = "synthetic-directive-profile"
APPLICATION_ID = "synthetic-directive-application"


class _FakeSender:
    """Trap that records any attempted provider/network operation."""

    instances = []

    def __init__(self, origin=None, check=None, **kwargs):
        self.origin = origin
        self.calls = []
        self.closed = False
        self.__class__.instances.append(self)

    def allowed(self, url):
        return False

    def get(self, *args, **kwargs):
        self.calls.append(("GET", args, kwargs))
        raise AssertionError("submission denial invoked the fake sender")

    def post(self, *args, **kwargs):
        self.calls.append(("POST", args, kwargs))
        raise AssertionError("submission denial invoked the fake sender")

    def close(self):
        self.closed = True


class SubmissionWithoutOwnerDirectiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-directive-000-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'directive.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.profile_version = self.store.save_profile({
            "id": PROFILE_ID,
            "name": "Synthetic Applicant",
            "email": "synthetic@example.test",
            "facts": [],
            "answers": [],
            "preferences": {},
        })
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="synthetic-directive-company",
                name="Synthetic Directive Company",
                domain="synthetic.example",
                parent_company_id=None,
                relationship_type=None,
            ))
            connection.execute(m.jobs.insert().values(
                id="synthetic-directive-job",
                company_id="synthetic-directive-company",
                requisition="SYNTHETIC-1",
                title="Synthetic Role",
                description="Synthetic role description.",
                skills=[],
                location="Remote",
                remote_type="REMOTE",
                attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id="synthetic-directive-route",
                job_id="synthetic-directive-job",
                company_id="synthetic-directive-company",
                provider="mock-ats",
                tenant="example",
                requisition="SYNTHETIC-1",
                url="http://127.0.0.1:1/ats/apply/SYNTHETIC-1",
            ))
            connection.execute(m.applications.insert().values(
                id=APPLICATION_ID,
                job_id="synthetic-directive-job",
                route_id="synthetic-directive-route",
                profile_id=PROFILE_ID,
                profile_version=self.profile_version,
                state="READY_TO_SUBMIT",
                target="REAL",
                fact_ids=[],
                trace=[],
                document_version=1,
                confirmation=None,
                created_at="2026-12-24T00:00:00Z",
                submitted_at=None,
            ))
            connection.execute(m.matches.insert().values(
                id="synthetic-directive-match",
                job_id="synthetic-directive-job",
                profile_id=PROFILE_ID,
                profile_version=self.profile_version,
                score=100,
                missing=[],
                components={},
            ))
        _FakeSender.instances = []

    def _application_snapshot(self):
        application = self.store.application(APPLICATION_ID)
        return {
            "state": application["state"],
            "confirmation": application["confirmation"],
            "submitted_at": application["submitted_at"],
            "trace": application["trace"],
        }

    def _forbidden_audit_actions(self):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.audit.c.action).where(
                m.audit.c.entity_id == APPLICATION_ID,
                m.audit.c.action.in_((
                    "SUBMITTING",
                    "CONFIRMED",
                    "APPLICATION_SUBMITTED",
                    admission.GRANTED,
                    admission.CONSUMED,
                )),
            )).scalars())

    def test_shared_admission_refuses_without_policy_or_owner_approval(self):
        # Default deployment policy is OFF and no live-intent grant exists.
        self.assertIs(
            configured_submission_policy({}).external_submissions_enabled,
            False,
        )
        before = self._application_snapshot()
        with patch.object(
            admission, "resolve_aggregator_redirect",
            side_effect=AssertionError("denied admission fetched a route"),
        ) as route_fetch, patch.object(
            mock_adapter, "sync_playwright",
            side_effect=AssertionError("denied admission opened a browser"),
        ):
            decision = admission.authorize_submission(
                self.store, APPLICATION_ID, confidence=100,
                intent_receipt_id=None,
            )
        self.assertFalse(decision.allowed)
        self.assertIn("EXTERNAL_SUBMISSION_DISABLED", decision.reasons)
        self.assertIn("USER_ENABLEMENT_REQUIRED", decision.reasons)
        self.assertIn("ACTUAL_USER_INTENT_REQUIRED", decision.reasons)
        self.assertIn("DURABLE_JOB_INTENT_REQUIRED", decision.reasons)
        route_fetch.assert_not_called()
        self.assertEqual(self._application_snapshot(), before)
        self.assertEqual(self._forbidden_audit_actions(), [])
        self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertTrue(all(not sender.calls for sender in _FakeSender.instances))

    def test_public_route_refuses_real_submission_without_policy_or_approval(self):
        before = self._application_snapshot()
        endpoint = (
            f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}/mock-run"
        )
        with patch.object(
            mock_adapter, "MockClient", side_effect=_FakeSender,
        ), patch(
            "apps.api.main.MockClient", side_effect=_FakeSender,
        ), patch.object(
            mock_adapter, "sync_playwright",
            side_effect=AssertionError("denied route opened a browser"),
        ):
            app = create_app(
                self.store, "http://127.0.0.1:1", self.root,
                operation_mode="FIXTURE",
            )
        with TestClient(app) as client:
            for payload in (
                {"submit": True},
                {"submit": True, "request_id": "without-owner-directive-0001"},
            ):
                with self.subTest(payload=payload):
                    response = client.post(endpoint, json=payload)
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(
                        response.json()["detail"],
                        "External submission is disabled; this application "
                        "supports manual preparation only",
                    )
        self.assertEqual(self._application_snapshot(), before)
        self.assertEqual(self._forbidden_audit_actions(), [])
        self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertTrue(_FakeSender.instances)
        self.assertTrue(all(not sender.calls for sender in _FakeSender.instances))

    def test_worker_entry_refuses_real_submission_without_outbound_call(self):
        operation_id = "synthetic-directive-queued-operation"
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id,
                kind="APPLY_MOCK",
                entity_id=APPLICATION_ID,
                params={
                    "submit": True,
                    "request_id": "without-owner-directive-0002",
                },
                state="QUEUED",
                error=None,
                updated_at="2026-12-24T00:00:00Z",
                attempt_count=0,
                progress=0,
                retry_count=0,
                recovery_metadata={},
                cancel_requested=False,
            ))
        before = self._application_snapshot()
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OPERATION_MODE": "FIXTURE",
        }), patch.object(
            mock_adapter, "MockClient", side_effect=_FakeSender,
        ), patch.object(
            mock_adapter, "sync_playwright",
            side_effect=AssertionError("denied worker opened a browser"),
        ) as playwright:
            result = execute_operation(operation_id)
        self.assertNotEqual(result["status"], "COMPLETED", result)
        playwright.assert_not_called()
        self.assertEqual(self._application_snapshot(), before)
        self.assertEqual(self._forbidden_audit_actions(), [])
        self.assertEqual(len(_FakeSender.instances), 1)
        self.assertTrue(_FakeSender.instances[0].closed)
        self.assertTrue(all(not sender.calls for sender in _FakeSender.instances))
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(
                m.operations.c.state, m.operations.c.error,
            ).where(m.operations.c.id == operation_id)).one()
        self.assertEqual(operation.state, "DEAD_LETTERED")
        self.assertIsNotNone(operation.error)


if __name__ == "__main__":
    unittest.main()
