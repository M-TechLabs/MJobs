"""Disjoint #143 restart/refusal witness for repeated expiry and normal review recovery.

Refs #143 (MJ-REQ-142, stays open). This independent file covers remaining
restart/refusal boundaries only: repeated browser auth expiry with a Store/API
restart between the second expiry and manual recovery, stale-attempt handoff
refusal, a submit request while still expired across restart, and normal
Workday review-caller declaration refusal after a profile change and restart.
Uses only the local synthetic fixture server, fictional credentials on the
owned profile, and headless Chromium; no live provider, real account, external
network, desktop window, or external submission is used.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from playwright.sync_api import sync_playwright
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.attempt_history import read_attempt_history
from services.applications.browser_profiles import browser_profile_path
from services.applications.preflight import latest_preflight
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration import test_application_form_review_flow as fixtures
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


@contextmanager
def _owned_profile(profile: Path):
    from services.applications.browser_profiles import begin_owned_browser_session

    session = begin_owned_browser_session(profile)
    try:
        yield
    except BaseException:
        session.abandon()
        raise
    assert session.end(), "owned session end must succeed"


def _execute_mounted_operation(store: Store, root: Path, origin: str, operation_id: str):
    with patch.dict(os.environ, {
        "MJOBS_DATABASE_URL": store.url,
        "MJOBS_OUTPUT_DIR": str(root),
        "MJOBS_MOCK_ORIGIN": origin,
        "MJOBS_OPERATION_MODE": "FIXTURE",
    }):
        return execute_operation(operation_id)


class MountedAuthExpiryRestartRefusal143Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-auth-restart-143-1255-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'auth-restart-143.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Profile"})
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        with self.store.engine.begin() as connection:
            route_id = self.store.application(self.application_id)["route_id"]
            self.route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == route_id)).mappings().one())
            connection.execute(update(m.routes).where(m.routes.c.id == route_id).values(
                url=f"{self.origin}/ats/apply/{self.route['requisition']}"
                    "?auth_expire_at=review"))
        record_mock_slot_reviews(self.store, self.application_id, self.origin)
        self.client = TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE"))

    def tearDown(self):
        if self.client is not None:
            self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def restart(self):
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE"))

    def detail(self):
        response = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def documents(self):
        response = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["documents"]

    def request_id(self, request_id: str):
        response = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}"
            f"/mock-runs/{request_id}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def latest_attempt_row(self):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == self.application_id).order_by(
                m.attempts.c.started_at.desc(),
                m.attempts.c.id.desc()).limit(1)).mappings().one())

    def sign_in_fixture_profile(self):
        profile = browser_profile_path(self.root / self.application_id)
        with _owned_profile(profile), sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=True)
            try:
                page = context.new_page()
                page.goto(self.origin + f"/ats/login/{self.route['requisition']}")
                page.get_by_label("Fixture username", exact=True).fill("fixture-user")
                page.get_by_label("Fixture password", exact=True).fill("fixture-password")
                page.get_by_role("button", name="Sign in", exact=True).click()
                page.wait_for_url("**/ats/apply/**")
            finally:
                context.close()

    def clear_fixture_cookies(self):
        profile = browser_profile_path(self.root / self.application_id)
        with _owned_profile(profile), sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=True)
            try:
                context.clear_cookies()
            finally:
                context.close()

    def counts(self):
        return httpx.get(self.origin + "/_test/request-counts").json()

    def test_restart_after_second_expiry_refuses_stale_handoff_and_submit_then_recovers(self):
        mock_run_url = (
            f"/profiles/fixture/applications/{self.application_id}/mock-run")
        expected_steps = [
            "NAVIGATE:COMPLETED", "DETECT_FORM:COMPLETED",
            "UPLOAD_RESUME:COMPLETED", "FILL_CONTACT:COMPLETED",
            "FILL_LOCATION:COMPLETED", "ANSWER_STANDARD:COMPLETED",
        ]
        before = self.store.application(self.application_id)
        documents_before = self.documents()

        # First expiry: initial submit-requesting admission stops at the login
        # barrier; the user signs in and completes one explicit dry-run resume.
        admitted = self.client.post(mock_run_url, json={
            "submit": True, "request_id": "restart-initial-143-1255",
        })
        self.assertEqual(admitted.status_code, 202, admitted.text)
        self.assertIs(admitted.json()["external_submission_enabled"], False)
        blocked = _execute_mounted_operation(
            self.store, self.root, self.origin, admitted.json()["operation_id"])
        self.assertEqual(blocked["status"], "BLOCKED", blocked)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        first_attempt = self.latest_attempt_row()
        self.assertEqual(first_attempt["state"], "AUTH_REQUIRED")
        self.assertEqual(first_attempt["steps"], expected_steps)
        first_history = read_attempt_history(self.store, "fixture", self.application_id)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})

        with patch("apps.api.manual_auth.open_mock_authentication",
                   return_value="MANUAL_AUTH_WINDOW_CLOSED") as opener:
            handoff = self.client.post(
                f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                json={"expected_attempt_id": first_attempt["id"]})
        self.assertEqual(handoff.status_code, 200, handoff.text)
        self.assertEqual(handoff.json()["attempt_id"], first_attempt["id"])
        opener.assert_called_once()
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        self.sign_in_fixture_profile()
        resumed = self.client.post(mock_run_url, json={
            "submit": False, "request_id": "restart-resume-1-143-1255",
        })
        self.assertEqual(resumed.status_code, 202, resumed.text)
        completed = _execute_mounted_operation(
            self.store, self.root, self.origin, resumed.json()["operation_id"])
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "DRY_RUN_COMPLETE")
        self.assertEqual(self.store.count("application_attempts"), 2)
        history_after_resume = read_attempt_history(
            self.store, "fixture", self.application_id)["attempts"]
        self.assertEqual(len(history_after_resume), 2)
        self.assertEqual(self.counts(), {"review": 1, "submit": 0})

        # Second expiry after clearing the owned profile session.
        self.clear_fixture_cookies()
        expired_again = self.client.post(mock_run_url, json={
            "submit": False, "request_id": "restart-expire-2-143-1255",
        })
        self.assertEqual(expired_again.status_code, 202, expired_again.text)
        blocked_second = _execute_mounted_operation(
            self.store, self.root, self.origin, expired_again.json()["operation_id"])
        self.assertEqual(blocked_second["status"], "BLOCKED", blocked_second)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        second_attempt = self.latest_attempt_row()
        self.assertEqual(second_attempt["state"], "AUTH_REQUIRED")
        self.assertEqual(second_attempt["steps"], expected_steps)
        self.assertNotEqual(second_attempt["id"], first_attempt["id"])
        self.assertEqual(self.store.count("application_attempts"), 3)
        history_after_second = read_attempt_history(
            self.store, "fixture", self.application_id)["attempts"]
        for previous in history_after_resume:
            self.assertEqual(
                next(row for row in history_after_second
                     if row["attempt_id"] == previous["attempt_id"]),
                previous,
            )
        self.assertEqual(
            next(row for row in history_after_second
                 if row["attempt_id"] == first_attempt["id"]),
            first_history["attempts"][0],
        )
        self.assertEqual(len(history_after_second), 3)
        self.assertEqual(
            next(row for row in history_after_second
                 if row["attempt_id"] == second_attempt["id"])["state"],
            "AUTH_REQUIRED",
        )
        self.assertEqual(self.counts(), {"review": 1, "submit": 0})

        # Restart the Store/API between the second expiry and any recovery.
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Restart readback opened a browser")):
            restarted = self.detail()
            self.assertEqual(restarted["state"], "AUTH_REQUIRED")
            self.assertEqual(len(restarted["attempts"]), 3)
            self.assertEqual(restarted["attempts"][-1]["id"], second_attempt["id"])
            self.assertEqual(restarted["attempts"][0]["steps"], expected_steps)
            self.assertEqual([row["category"] for row in restarted["review_blockers"]],
                             ["LOGIN"])
            self.assertEqual(self.documents(), documents_before)
            self.assertTrue(latest_preflight(self.store, self.application_id)["is_current"])
            self.assertEqual(self.request_id("restart-expire-2-143-1255")["state"],
                             "BLOCKED")
            self.assertEqual(self.request_id("restart-expire-2-143-1255")["error_code"],
                             "AUTH_REQUIRED")
            self.assertIs(self.request_id("restart-expire-2-143-1255")
                          ["external_submission_enabled"], False)
            self.assertEqual(httpx.get(
                self.origin + f"/ats/receipts/{self.application_id}").json(),
                {"status": "not_found"})
            self.assertEqual(self.client.get(
                f"/profiles/other/applications/{self.application_id}").status_code,
                404)

            # A stale attempt handoff is refused before any browser action.
            with patch("apps.api.manual_auth.open_mock_authentication") as stale_opener:
                stale = self.client.post(
                    f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                    json={"expected_attempt_id": first_attempt["id"]})
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertEqual(stale.json(), {
                "detail": "The stopped attempt changed; reload before opening it"})
            stale_opener.assert_not_called()
            self.assertEqual(self.store.application(self.application_id)["state"],
                             "AUTH_REQUIRED")
            self.assertEqual(self.store.count("application_attempts"), 3)
            self.assertEqual(self.counts(), {"review": 1, "submit": 0})

            # Foreign-profile handoff is not found.
            foreign = self.client.post(
                f"/profiles/other/applications/{self.application_id}/manual-auth",
                json={"expected_attempt_id": second_attempt["id"]})
            self.assertEqual(foreign.status_code, 404, foreign.text)

            # The correct handoff binds only the newest stopped attempt.
            with patch("apps.api.manual_auth.open_mock_authentication",
                       return_value="MANUAL_AUTH_WINDOW_CLOSED") as opener:
                handoff_again = self.client.post(
                    f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                    json={"expected_attempt_id": second_attempt["id"]})
            self.assertEqual(handoff_again.status_code, 200, handoff_again.text)
            self.assertEqual(handoff_again.json(), {
                "status": "MANUAL_AUTH_WINDOW_CLOSED",
                "application_id": self.application_id,
                "attempt_id": second_attempt["id"],
            })
            opener.assert_called_once()
            self.assertEqual(self.store.application(self.application_id)["state"],
                             "AUTH_REQUIRED")
            self.assertEqual(self.store.count("application_attempts"), 3)

        # A submit-requesting admission while still expired after the restart
        # also stops at the barrier without submitting or creating a receipt.
        submit_while_expired = self.client.post(mock_run_url, json={
            "submit": True, "request_id": "restart-expired-submit-143-1255",
        })
        self.assertEqual(submit_while_expired.status_code, 202,
                         submit_while_expired.text)
        self.assertIs(submit_while_expired.json()["external_submission_enabled"], False)
        blocked_submit = _execute_mounted_operation(
            self.store, self.root, self.origin,
            submit_while_expired.json()["operation_id"])
        self.assertEqual(blocked_submit["status"], "BLOCKED", blocked_submit)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        self.assertEqual(self.store.count("application_attempts"), 4)
        self.assertEqual(self.counts(), {"review": 1, "submit": 0})

        # Sign in, queue a separate explicit dry-run resume, then restart the
        # Store/API again before the worker executes it.
        self.sign_in_fixture_profile()
        queued = self.client.post(mock_run_url, json={
            "submit": False, "request_id": "restart-recover-2-143-1255",
        })
        self.assertEqual(queued.status_code, 202, queued.text)
        queued_body = queued.json()
        self.assertEqual(queued_body["state"], "QUEUED")
        self.assertFalse(queued_body["replayed"])
        self.assertIs(queued_body["external_submission_enabled"], False)
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Resume replay opened a browser")):
            replay = self.client.post(mock_run_url, json={
                "submit": False, "request_id": "restart-recover-2-143-1255",
            })
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json()["operation_id"], queued_body["operation_id"])
            self.assertTrue(replay.json()["replayed"])
            self.assertEqual(replay.json()["state"], "QUEUED")
            self.assertIs(replay.json()["external_submission_enabled"], False)
            lookup = self.request_id("restart-recover-2-143-1255")
            self.assertEqual(lookup["operation_id"], queued_body["operation_id"])
            self.assertEqual(lookup["state"], "QUEUED")
            self.assertIs(lookup["external_submission_enabled"], False)
            self.assertEqual(self.store.application(self.application_id)["state"],
                             "AUTH_REQUIRED")
            self.assertEqual(self.store.count("application_attempts"), 4)
            self.assertEqual(self.counts(), {"review": 1, "submit": 0})

        resumed_again = _execute_mounted_operation(
            self.store, self.root, self.origin, queued_body["operation_id"])
        self.assertEqual(resumed_again["status"], "COMPLETED", resumed_again)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "DRY_RUN_COMPLETE")
        self.assertEqual(self.store.count("application_attempts"), 5)
        self.assertEqual(self.counts(), {"review": 2, "submit": 0})
        self.assertEqual(httpx.get(
            self.origin + f"/ats/receipts/{self.application_id}").json(),
            {"status": "not_found"})

        final_history = read_attempt_history(
            self.store, "fixture", self.application_id)["attempts"]
        self.assertEqual(len(final_history), 5)
        for earlier in (first_attempt, second_attempt):
            self.assertEqual(
                next(row for row in final_history
                     if row["attempt_id"] == earlier["id"]),
                next(row for row in history_after_second
                     if row["attempt_id"] == earlier["id"]),
            )

        # Final Store/API reopen keeps every outcome and opens no browser.
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Final readback opened a browser")):
            final_detail = self.detail()
            self.assertEqual(final_detail["state"], "DRY_RUN_COMPLETE")
            self.assertEqual(len(final_detail["attempts"]), 5)
            self.assertEqual(self.documents(), documents_before)
            for key in ("fact_ids", "route_id", "profile_version",
                        "document_version", "target"):
                self.assertEqual(self.store.application(self.application_id)[key],
                                 before[key], key)
            expected_operations = {
                "restart-initial-143-1255": ("BLOCKED", "AUTH_REQUIRED"),
                "restart-resume-1-143-1255": ("COMPLETED", None),
                "restart-expire-2-143-1255": ("BLOCKED", "AUTH_REQUIRED"),
                "restart-expired-submit-143-1255": ("BLOCKED", "AUTH_REQUIRED"),
                "restart-recover-2-143-1255": ("COMPLETED", None),
            }
            for request_id, (state, error_code) in expected_operations.items():
                row = self.request_id(request_id)
                self.assertEqual(row["state"], state, request_id)
                self.assertEqual(row["error_code"], error_code, request_id)
                self.assertIs(row["external_submission_enabled"], False)
            self.assertEqual(
                read_attempt_history(self.store, "fixture", self.application_id)
                ["external_submission_enabled"], False)
            self.assertIsNone(self.store.application(self.application_id)["confirmation"])
            self.assertEqual(self.counts(), {"review": 2, "submit": 0})


BASE_TIME = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
OLD_REQUEST_ID = "normal-refusal-restart-143-1255"
RECOVERY_REQUEST_ID = "normal-refusal-recovery-143-1255"


class NormalReviewerStaleRestartRefusal143Tests(unittest.TestCase):
    tearDown = fixtures.ApplicationFormReviewFlowTests.tearDown
    _new_store = fixtures.ApplicationFormReviewFlowTests._new_store

    def setUp(self):
        fixtures.ApplicationFormReviewFlowTests.setUp(self)
        self.route_url = (
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/US/Engineer_R1"
        )
        application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(provider="workday", tenant="acme", requisition="R1",
                     url=self.route_url))
        response = self.client.post(self.reviews_url(), json={
            "request_id": OLD_REQUEST_ID,
        })
        self.assertEqual(response.status_code, 202, response.text)
        self.review_id = response.json()["operation_id"]
        self.body = {
            "user_completed_authentication": True,
            "expected_route_url": self.route_url,
            "expires_in_seconds": 60,
        }

    def reviews_url(self):
        return f"/profiles/fixture/applications/{self.application_id}/form-reviews"

    def completion_url(self, review_operation_id=None):
        return (
            f"/profiles/fixture/applications/{self.application_id}"
            f"/manual-auth/reviews/{review_operation_id or self.review_id}"
            "/completion"
        )

    def reopen(self):
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def assert_no_session_material(self, response):
        self.assertNotIn("set-cookie", {key.lower() for key in response.headers})
        for marker in ("mock_session", "cookies", "password", "access_token",
                       "browser_profile", "authenticated_session_available\": true"):
            self.assertNotIn(marker, response.text)

    def audit_rows(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]

    def assert_application_unchanged(self, before):
        current = self.store.application(self.application_id)
        self.assertEqual(current["state"], before["state"])
        self.assertEqual(current["trace"], before["trace"])
        self.assertEqual(current["route_id"], before["route_id"])
        self.assertEqual(current["profile_version"], before["profile_version"])
        self.assertEqual(current["document_version"], before["document_version"])
        self.assertEqual(current["fact_ids"], before["fact_ids"])
        self.assertIsNone(current["confirmation"])
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_restart_profile_change_refuses_stale_declaration_and_fresh_review_recovers(self):
        before_application = self.store.application(self.application_id)
        with patch("services.applications.manual_auth._utc_now",
                   return_value=BASE_TIME):
            declared = self.client.put(self.completion_url(), json=self.body)
        self.assertEqual(declared.status_code, 200, declared.text)
        self.assertEqual(declared.json()["status"], "USER_DECLARED")
        self.assertIs(declared.json()["authenticated_session_available"], False)
        self.assert_no_session_material(declared)

        # The active declaration readback survives a Store/API reopen.
        self.reopen()
        with patch("services.applications.manual_auth._utc_now",
                   return_value=BASE_TIME + timedelta(seconds=1)):
            for suffix in (f"/{OLD_REQUEST_ID}", "/latest"):
                response = self.client.get(self.reviews_url() + suffix)
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["state"], "QUEUED")
                self.assertEqual(body["user_auth_declaration"]["status"],
                                 "USER_DECLARED")
                self.assertEqual(
                    body["user_auth_declaration"]["review_operation_id"],
                    self.review_id)
                self.assertIs(
                    body["user_auth_declaration"]["authenticated_session_available"],
                    False)
                self.assert_no_session_material(response)
            active = self.client.get(self.completion_url())
            self.assertEqual(active.status_code, 200, active.text)
            self.assertEqual(active.json()["status"], "USER_DECLARED")
            self.assert_no_session_material(active)

        # An ordinary profile change after the restart changes the frozen review
        # identity, so the old declaration must fail closed everywhere.
        profile = self.store.profile("fixture")
        profile["name"] = "Changed synthetic profile after restart"
        self.store.save_profile(profile, expected_version=profile["version"])
        audit_before = self.audit_rows()
        with patch("services.applications.manual_auth._utc_now",
                   return_value=BASE_TIME + timedelta(seconds=1)):
            exact = self.client.get(self.reviews_url() + f"/{OLD_REQUEST_ID}")
            self.assertEqual(exact.status_code, 200, exact.text)
            self.assertEqual(exact.json()["state"], "QUEUED")
            self.assertIsNone(exact.json()["user_auth_declaration"])
            self.assert_no_session_material(exact)
            latest = self.client.get(self.reviews_url() + "/latest")
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(latest.json()["state"], "UNKNOWN")
            self.assertIsNone(latest.json().get("user_auth_declaration"))
            self.assert_no_session_material(latest)
            stale_get = self.client.get(self.completion_url())
            stale_put = self.client.put(self.completion_url(), json=self.body)
            stale_delete = self.client.delete(self.completion_url())
            foreign_get = self.client.get(
                f"/profiles/other/applications/{self.application_id}"
                f"/manual-auth/reviews/{self.review_id}/completion")
            foreign_put = self.client.put(
                f"/profiles/other/applications/{self.application_id}"
                f"/manual-auth/reviews/{self.review_id}/completion",
                json=self.body)
        for response in (stale_get, stale_put, stale_delete):
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json(),
                             {"detail": {"code": "AUTH_COMPLETION_STALE"}})
            self.assert_no_session_material(response)
        for response in (foreign_get, foreign_put):
            self.assertEqual(response.status_code, 404, response.text)
            self.assertEqual(response.json(),
                             {"detail": {"code": "AUTH_COMPLETION_NOT_FOUND"}})
            self.assert_no_session_material(response)
        self.assertEqual(self.audit_rows(), audit_before)
        self.assert_application_unchanged(before_application)

        # Reopening again keeps the stale refusal and hidden declaration.
        self.reopen()
        with patch("services.applications.manual_auth._utc_now",
                   return_value=BASE_TIME + timedelta(seconds=1)):
            exact = self.client.get(self.reviews_url() + f"/{OLD_REQUEST_ID}")
            self.assertEqual(exact.status_code, 200, exact.text)
            self.assertEqual(exact.json()["state"], "QUEUED")
            self.assertIsNone(exact.json()["user_auth_declaration"])
            latest = self.client.get(self.reviews_url() + "/latest")
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(latest.json()["state"], "UNKNOWN")
            self.assertIsNone(latest.json().get("user_auth_declaration"))
            reopened_get = self.client.get(self.completion_url())
            reopened_put = self.client.put(self.completion_url(), json=self.body)
            reopened_delete = self.client.delete(self.completion_url())
        for response in (reopened_get, reopened_put, reopened_delete):
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json(),
                             {"detail": {"code": "AUTH_COMPLETION_STALE"}})
            self.assert_no_session_material(response)
        self.assertEqual(self.audit_rows(), audit_before)
        self.assert_application_unchanged(before_application)

        # A fresh review admitted after the profile change is the explicit
        # recovery path; old stale readbacks stay hidden and refused.
        recovery_time = BASE_TIME + timedelta(seconds=2)
        with patch("services.applications.manual_auth._utc_now",
                   return_value=recovery_time):
            new_review = self.client.post(self.reviews_url(), json={
                "request_id": RECOVERY_REQUEST_ID,
            })
            self.assertEqual(new_review.status_code, 202, new_review.text)
            new_review_id = new_review.json()["operation_id"]
            self.assertNotEqual(new_review_id, self.review_id)
            latest_before = self.client.get(self.reviews_url() + "/latest")
            self.assertEqual(latest_before.status_code, 200, latest_before.text)
            self.assertEqual(latest_before.json()["request_id"], RECOVERY_REQUEST_ID)
            self.assertIsNone(latest_before.json()["user_auth_declaration"])
            new_declared = self.client.put(
                self.completion_url(new_review_id), json=self.body)
            self.assertEqual(new_declared.status_code, 200, new_declared.text)
            self.assertEqual(new_declared.json()["status"], "USER_DECLARED")
            self.assertEqual(
                new_declared.json()["review_operation_id"], new_review_id)
            self.assertEqual(
                new_declared.json()["expires_at"],
                (recovery_time + timedelta(seconds=60)).isoformat())
            self.assert_no_session_material(new_declared)
            latest = self.client.get(self.reviews_url() + "/latest")
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(latest.json()["request_id"], RECOVERY_REQUEST_ID)
            self.assertEqual(
                latest.json()["user_auth_declaration"]["review_operation_id"],
                new_review_id)
            self.assert_no_session_material(latest)
            old_exact = self.client.get(
                self.reviews_url() + f"/{OLD_REQUEST_ID}")
            self.assertEqual(old_exact.status_code, 200, old_exact.text)
            self.assertIsNone(old_exact.json()["user_auth_declaration"])
            old_get = self.client.get(self.completion_url())
            self.assertEqual(old_get.status_code, 409, old_get.text)
            self.assertEqual(old_get.json(),
                             {"detail": {"code": "AUTH_COMPLETION_STALE"}})

        # Reopen after recovery: the new declaration survives while the old
        # stale review remains hidden and refused.
        self.reopen()
        with patch("services.applications.manual_auth._utc_now",
                   return_value=BASE_TIME + timedelta(seconds=3)):
            latest = self.client.get(self.reviews_url() + "/latest")
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(latest.json()["request_id"], RECOVERY_REQUEST_ID)
            self.assertEqual(
                latest.json()["user_auth_declaration"]["review_operation_id"],
                new_review_id)
            self.assert_no_session_material(latest)
            old_exact = self.client.get(
                self.reviews_url() + f"/{OLD_REQUEST_ID}")
            self.assertEqual(old_exact.status_code, 200, old_exact.text)
            self.assertIsNone(old_exact.json()["user_auth_declaration"])
            old_get = self.client.get(self.completion_url())
            self.assertEqual(old_get.status_code, 409, old_get.text)
            self.assertEqual(old_get.json(),
                             {"detail": {"code": "AUTH_COMPLETION_STALE"}})
            new_get = self.client.get(self.completion_url(new_review_id))
            self.assertEqual(new_get.status_code, 200, new_get.text)
            self.assertEqual(new_get.json()["status"], "USER_DECLARED")
            self.assert_no_session_material(new_get)

        self.assert_application_unchanged(before_application)
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertIsNone(self.store.application(self.application_id)["confirmation"])
        with self.store.engine.connect() as connection:
            declarations = list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "USER_AUTH_COMPLETION_DECLARED",
            )).scalars())
        self.assertEqual(len(declarations), 2)
        serialized = json.dumps(declarations)
        for private_key in ("cookies", "password", "access_token", "browser_profile"):
            self.assertNotIn(private_key, serialized)


if __name__ == "__main__":
    unittest.main()
