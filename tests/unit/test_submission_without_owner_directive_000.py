"""MJ-REQ-000 #1: normal submission boundaries fail closed without consent.

These tests use only synthetic SQLite rows and a fake outbound sender. They
exercise the public route, the worker operation entry and the shared admission
gate. No employer/provider is contacted and no application is submitted.
"""

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import socket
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

    def _attempt(self, method, *args, **kwargs):
        self.calls.append((method, args, kwargs))
        raise AssertionError("submission denial invoked the fake sender")

    def get(self, *args, **kwargs):
        return self._attempt("GET", *args, **kwargs)

    def post(self, *args, **kwargs):
        return self._attempt("POST", *args, **kwargs)

    def request(self, *args, **kwargs):
        return self._attempt("REQUEST", *args, **kwargs)

    def stream(self, *args, **kwargs):
        return self._attempt("STREAM", *args, **kwargs)

    def head(self, *args, **kwargs):
        return self._attempt("HEAD", *args, **kwargs)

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
            "target": application["target"],
            "route_id": application["route_id"],
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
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

    def _assert_no_sender_activity(self, *, require_instances=True):
        if require_instances:
            self.assertTrue(_FakeSender.instances)
        for sender in _FakeSender.instances:
            self.assertEqual(sender.calls, [])

    @contextmanager
    def _trap_outbound(self):
        """Trap sender construction, browser launch, route probes and sockets."""
        with ExitStack() as stack:
            traps = {}
            for target in (
                "apps.api.main.MockClient",
                "apps.api.runtime_routes.MockClient",
                "services.applications.mock_adapter.MockClient",
                "services.applications.confirmation_recovery.MockClient",
                "services.applications.manual_auth.MockClient",
                "services.applications.manual_auth_host.MockClient",
                "services.applications.manual_auth_isolated.MockClient",
                "services.discovery.pipeline.MockClient",
                "workers.tasks.MockClient",
            ):
                traps[target] = stack.enter_context(patch(target, new=_FakeSender))
            browser_error = AssertionError("submission denial opened a browser")
            traps["mock_playwright"] = stack.enter_context(patch.object(
                mock_adapter, "sync_playwright", side_effect=browser_error))
            traps["owned_playwright"] = stack.enter_context(patch(
                "services.applications.owned_ats_execution.sync_playwright",
                side_effect=AssertionError(
                    "submission denial opened a browser")))
            traps["playwright"] = stack.enter_context(patch(
                "playwright.sync_api.sync_playwright",
                side_effect=AssertionError(
                    "submission denial opened a browser")))
            traps["route_fetch"] = stack.enter_context(patch.object(
                admission, "resolve_aggregator_redirect",
                side_effect=AssertionError("submission denial fetched a route")))
            traps["network"] = stack.enter_context(patch.object(
                socket, "create_connection",
                side_effect=AssertionError(
                    "submission denial opened a network connection")))
            yield traps

    def test_shared_admission_refuses_without_policy_or_owner_approval(self):
        # Default deployment policy is OFF and no live-intent grant exists.
        self.assertIs(
            configured_submission_policy({}).external_submissions_enabled,
            False,
        )
        before = self._application_snapshot()
        with self._trap_outbound() as traps:
            decision = admission.authorize_submission(
                self.store, APPLICATION_ID, confidence=100,
                intent_receipt_id=None,
            )
            traps["route_fetch"].assert_not_called()
            traps["network"].assert_not_called()
        self.assertFalse(decision.allowed)
        for reason in (
            "EXTERNAL_SUBMISSION_DISABLED",
            "USER_ENABLEMENT_REQUIRED",
            "ACTUAL_USER_INTENT_REQUIRED",
            "DURABLE_JOB_INTENT_REQUIRED",
        ):
            self.assertIn(reason, decision.reasons)
        self.assertEqual(self._application_snapshot(), before)
        self.assertEqual(self._forbidden_audit_actions(), [])
        self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertEqual(self.store.count("application_attempts"), 0)
        self._assert_no_sender_activity(require_instances=False)

    def test_public_route_refuses_real_submission_without_policy_or_approval(self):
        before = self._application_snapshot()
        endpoint = (
            f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}/mock-run"
        )
        with self._trap_outbound() as traps:
            app = create_app(
                self.store, "http://127.0.0.1:1", self.root,
                operation_mode="FIXTURE",
            )
            self.assertTrue(_FakeSender.instances)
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
                        self.assertEqual(
                            self.store.count("worker_operations"), 0)
                        self.assertEqual(
                            self.store.count("application_attempts"), 0)
                        self._assert_no_sender_activity()
            traps["route_fetch"].assert_not_called()
            traps["network"].assert_not_called()
            self._assert_no_sender_activity()
        self.assertEqual(self._application_snapshot(), before)
        self.assertEqual(self._forbidden_audit_actions(), [])
        self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertEqual(self.store.count("application_attempts"), 0)
        self._assert_no_sender_activity()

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
        with self._trap_outbound() as traps:
            with patch.dict(os.environ, {
                "MJOBS_DATABASE_URL": self.url,
                "MJOBS_OUTPUT_DIR": str(self.root),
                "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                "MJOBS_OPERATION_MODE": "FIXTURE",
            }):
                result = execute_operation(operation_id)
            self.assertNotEqual(result["status"], "COMPLETED", result)
            self._assert_no_sender_activity()
            self.assertTrue(
                all(sender.closed for sender in _FakeSender.instances))
            # The worker adapter's pre-existing target guard refuses REAL
            # before any browser or network path.
            with self.assertRaisesRegex(
                    ValueError,
                    "supports only the configured local mock origin"):
                mock_adapter.apply_mock(
                    self.store, APPLICATION_ID, "http://127.0.0.1:1",
                    self.root, submit=True, request_id=operation_id,
                )
            # The shared admission gate independently refuses the same row, so
            # the worker cannot rely on the adapter target guard alone.
            decision = admission.authorize_submission(
                self.store, APPLICATION_ID, confidence=100,
                intent_receipt_id=None,
            )
            traps["route_fetch"].assert_not_called()
            traps["network"].assert_not_called()
            self._assert_no_sender_activity()
            self.assertTrue(
                all(sender.closed for sender in _FakeSender.instances))
        self.assertFalse(decision.allowed)
        self.assertIn("EXTERNAL_SUBMISSION_DISABLED", decision.reasons)
        self.assertIn("ACTUAL_USER_INTENT_REQUIRED", decision.reasons)
        self.assertIn("DURABLE_JOB_INTENT_REQUIRED", decision.reasons)
        self.assertEqual(self._application_snapshot(), before)
        self.assertEqual(self._forbidden_audit_actions(), [])
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(
                m.operations.c.state, m.operations.c.error,
            ).where(m.operations.c.id == operation_id)).one()
        self.assertEqual(operation.state, "DEAD_LETTERED")
        self.assertIsNotNone(operation.error)


if __name__ == "__main__":
    unittest.main()
