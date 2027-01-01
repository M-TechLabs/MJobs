"""Mounted normal-caller AUTH_REQUIRED barrier and explicit resume witness (#143).

Refs #143 (stays open). Exercises the production API admission
(POST .../mock-run), the production worker execute_operation path, mounted
readback/restart, the manual-auth handoff, and a separate non-submitting
resume over the local synthetic fixture server only. Chromium runs headless;
no live provider, real account, credential, desktop window, external network,
or external submission is used.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from playwright.sync_api import sync_playwright
from sqlalchemy import select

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
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


@contextmanager
def owned_profile(profile):
    """The synthetic manual sign-in uses the product's owned-session boundary."""
    from services.applications.browser_profiles import begin_owned_browser_session

    session = begin_owned_browser_session(profile)
    try:
        yield
    except BaseException:
        session.abandon()
        raise
    assert session.end(), "owned session end must succeed"


def execute_mounted_operation(store: Store, root: Path, origin: str, operation_id: str):
    with patch.dict(os.environ, {
        "MJOBS_DATABASE_URL": store.url,
        "MJOBS_OUTPUT_DIR": str(root),
        "MJOBS_MOCK_ORIGIN": origin,
        "MJOBS_OPERATION_MODE": "FIXTURE",
    }):
        return execute_operation(operation_id)


class MountedAuthRequiredWorker143Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-mounted-auth-143-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'mounted-auth.db').as_posix()}"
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
        job = next(
            row for row in self.store.jobs("fixture") if row["requisition"] == "B"
        )
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        with self.store.engine.begin() as connection:
            route_id = self.store.application(self.application_id)["route_id"]
            self.route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == route_id)).mappings().one())
            connection.execute(
                m.routes.update()
                .where(m.routes.c.id == route_id)
                .values(
                    url=f"{self.origin}/ats/apply/{self.route['requisition']}"
                        "?auth_expire_at=review"
                )
            )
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

    def attempt_row(self):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == self.application_id)).mappings().one())

    def latest_attempt_row(self):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == self.application_id).order_by(
                m.attempts.c.started_at.desc(),
                m.attempts.c.id.desc()).limit(1)).mappings().one())

    def request_id(self, request_id: str):
        response = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}"
            f"/mock-runs/{request_id}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def apply_mock_count(self):
        with self.store.engine.connect() as connection:
            return len(connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "APPLY_MOCK",
                m.operations.c.entity_id == self.application_id,
            )).scalars().all())

    def sign_in_fixture_profile(self):
        profile = browser_profile_path(self.root / self.application_id)
        with owned_profile(profile), sync_playwright() as playwright:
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
        with owned_profile(profile), sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=True)
            try:
                context.clear_cookies()
            finally:
                context.close()

    def test_mounted_worker_barrier_readback_restart_manual_auth_and_explicit_resume(self):
        before = self.store.application(self.application_id)
        documents_before = self.documents()
        mock_run_url = (
            f"/profiles/fixture/applications/{self.application_id}/mock-run")

        # Mounted admission plus the real production worker hit the review-stage
        # synthetic login barrier without refreshing or submitting.
        admitted = self.client.post(mock_run_url, json={
            "submit": True,
            "request_id": "mounted-review-barrier-143",
        })
        self.assertEqual(admitted.status_code, 202, admitted.text)
        admitted_body = admitted.json()
        self.assertEqual(admitted_body["state"], "QUEUED")
        self.assertIs(admitted_body["external_submission_enabled"], False)
        blocked = execute_mounted_operation(
            self.store, self.root, self.origin, admitted_body["operation_id"])
        self.assertEqual(blocked["status"], "BLOCKED", blocked)

        detail = self.detail()
        attempt = self.attempt_row()
        attempt_steps = [
            "NAVIGATE:COMPLETED", "DETECT_FORM:COMPLETED",
            "UPLOAD_RESUME:COMPLETED", "FILL_CONTACT:COMPLETED",
            "FILL_LOCATION:COMPLETED", "ANSWER_STANDARD:COMPLETED",
        ]
        self.assertEqual(detail["state"], "AUTH_REQUIRED")
        self.assertIn("AUTH_REQUIRED", detail["trace"])
        self.assertIsNone(detail["confirmation"])
        self.assertEqual(detail["question_preflight"]["result"], "PASS")
        self.assertTrue(detail["question_preflight"]["is_current"])
        self.assertEqual([row["category"] for row in detail["review_blockers"]],
                         ["LOGIN"])
        self.assertEqual(detail["review_blockers"][0]["source"],
                         "application_state")
        self.assertEqual(detail["review_blockers"][0]["persisted_codes"],
                         ["AUTH_REQUIRED"])
        self.assertEqual(len(detail["attempts"]), 1)
        self.assertEqual(detail["attempts"][0]["state"], "AUTH_REQUIRED")
        self.assertEqual(detail["attempts"][0]["steps"], attempt_steps)
        self.assertEqual(attempt["steps"], attempt_steps)
        for key in ("fact_ids", "route_id", "profile_version", "document_version",
                    "target"):
            self.assertEqual(detail[key], before[key], key)
        self.assertEqual(self.documents(), documents_before)
        self.assertTrue(latest_preflight(self.store, self.application_id)["is_current"])
        history = read_attempt_history(self.store, "fixture", self.application_id)
        self.assertEqual(history["attempts"][0]["state"], "AUTH_REQUIRED")
        self.assertEqual(history["attempts"][0]["error_code"], "AUTH_REQUIRED")
        self.assertFalse(history["external_submission_enabled"])
        barrier_readback = self.request_id("mounted-review-barrier-143")
        self.assertEqual(barrier_readback["state"], "BLOCKED")
        self.assertEqual(barrier_readback["error_code"], "AUTH_REQUIRED")
        self.assertIs(barrier_readback["external_submission_enabled"], False)
        self.assertNotIn("mock_session", barrier_readback)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})
        self.assertEqual(httpx.get(
            self.origin + f"/ats/receipts/{self.application_id}").json(),
            {"status": "not_found"})

        # Readback and restart never open a browser or lose the stopped attempt.
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Restart readback opened a browser")):
            restarted = self.detail()
            self.assertEqual(restarted["state"], "AUTH_REQUIRED")
            self.assertEqual(restarted["attempts"][0]["steps"], attempt_steps)
            self.assertEqual([row["category"] for row in restarted["review_blockers"]],
                             ["LOGIN"])
            self.assertEqual(self.documents(), documents_before)
            self.assertEqual(
                read_attempt_history(self.store, "fixture", self.application_id),
                history)
            self.assertEqual(self.request_id("mounted-review-barrier-143")["state"],
                             "BLOCKED")
            foreign = self.client.get(
                f"/profiles/other/applications/{self.application_id}")
            self.assertEqual(foreign.status_code, 404)

            # Explicit manual-auth handoff binds the exact stopped attempt and
            # leaves progress, attempts, and state unchanged.
            attempts_before = self.store.count("application_attempts")
            with patch("apps.api.manual_auth.open_mock_authentication",
                       return_value="MANUAL_AUTH_WINDOW_CLOSED") as open_window:
                signed_in = self.client.post(
                    f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                    json={"expected_attempt_id": attempt["id"]})
            self.assertEqual(signed_in.status_code, 200, signed_in.text)
            self.assertEqual(signed_in.json(), {
                "status": "MANUAL_AUTH_WINDOW_CLOSED",
                "application_id": self.application_id,
                "attempt_id": attempt["id"],
            })
            open_window.assert_called_once()
            self.assertEqual(open_window.call_args.kwargs["application_id"],
                             self.application_id)
            self.assertEqual(open_window.call_args.kwargs["attempt_id"],
                             attempt["id"])
            self.assertEqual(open_window.call_args.kwargs["mock_origin"], self.origin)
            self.assertNotIn("mock_session", signed_in.text)
            self.assertNotIn("fixture-password", signed_in.text)
            self.assertNotIn("set-cookie",
                             {key.lower() for key in signed_in.headers})
            self.assertEqual(self.store.application(self.application_id)["state"],
                             "AUTH_REQUIRED")
            self.assertEqual(self.store.count("application_attempts"),
                             attempts_before)
            self.assertEqual(self.detail()["attempts"][0]["steps"], attempt_steps)
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

        # The user signs in manually on the same owned persistent fixture profile.
        profile = browser_profile_path(self.root / self.application_id)
        self.assertTrue(profile.is_dir())
        self.assertEqual(
            profile.resolve(),
            (self.root / self.application_id / "browser-profile").resolve())
        with owned_profile(profile), sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=True)
            try:
                page = context.new_page()
                page.goto(self.origin + f"/ats/login/{self.route['requisition']}")
                page.get_by_label("Fixture username", exact=True).fill("fixture-user")
                page.get_by_label("Fixture password", exact=True).fill(
                    "fixture-password")
                page.get_by_role("button", name="Sign in", exact=True).click()
                page.wait_for_url("**/ats/apply/**")
            finally:
                context.close()

        # A separate explicit non-submitting resume is admitted and idempotent.
        queued = self.client.post(mock_run_url, json={
            "submit": False,
            "request_id": "mounted-review-resume-143",
        })
        self.assertEqual(queued.status_code, 202, queued.text)
        queued_body = queued.json()
        self.assertEqual(queued_body["state"], "QUEUED")
        self.assertFalse(queued_body["replayed"])
        self.assertIs(queued_body["external_submission_enabled"], False)
        replay = self.client.post(mock_run_url, json={
            "submit": False,
            "request_id": "mounted-review-resume-143",
        })
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()["operation_id"], queued_body["operation_id"])
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        self.assertEqual(self.store.count("application_attempts"), attempts_before)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

        resumed = execute_mounted_operation(
            self.store, self.root, self.origin, queued_body["operation_id"])
        self.assertEqual(resumed["status"], "COMPLETED", resumed)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "DRY_RUN_COMPLETE")
        resumed_history = read_attempt_history(
            self.store, "fixture", self.application_id)["attempts"]
        self.assertEqual(len(resumed_history), 2)
        self.assertEqual(
            next(row for row in resumed_history
                 if row["attempt_id"] == attempt["id"]),
            history["attempts"][0],
        )
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 1, "submit": 0})
        self.assertEqual(httpx.get(
            self.origin + f"/ats/receipts/{self.application_id}").json(),
            {"status": "not_found"})

        # Final readback after restart preserves both the terminal barrier
        # attempt and the separate completed dry-run admission.
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Final readback opened a browser")):
            final_detail = self.detail()
            self.assertEqual(final_detail["state"], "DRY_RUN_COMPLETE")
            self.assertEqual(len(final_detail["attempts"]), 2)
            self.assertEqual(self.request_id("mounted-review-barrier-143")["state"],
                             "BLOCKED")
            self.assertEqual(self.request_id("mounted-review-resume-143")["state"],
                             "COMPLETED")
            self.assertEqual(
                read_attempt_history(self.store, "fixture", self.application_id)
                ["external_submission_enabled"],
                False,
            )
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                             {"review": 1, "submit": 0})

    def test_api_reopen_replay_preserves_expiry_readback_and_never_submits(self):
        """Reopen the API around replay/worker boundaries for the same request IDs.

        Refs #143 (stays open). This is distinct from the mounted flow above:
        the original submitting request is replayed after a database/API reopen
        and must stay terminal BLOCKED/AUTH_REQUIRED, while the explicit
        non-submitting resume is queued, replayed across another reopen, and
        only then executed by the production worker. Only the local synthetic
        fixture is contacted; headless Chromium uses only fictional fixture
        sign-in credentials for the owned profile.
        """
        mock_run_url = (
            f"/profiles/fixture/applications/{self.application_id}/mock-run")

        admitted = self.client.post(mock_run_url, json={
            "submit": True,
            "request_id": "reopen-review-barrier-143",
        })
        self.assertEqual(admitted.status_code, 202, admitted.text)
        barrier_operation_id = admitted.json()["operation_id"]
        self.assertFalse(admitted.json()["replayed"])
        self.assertIs(admitted.json()["external_submission_enabled"], False)
        blocked = execute_mounted_operation(
            self.store, self.root, self.origin, barrier_operation_id)
        self.assertEqual(blocked["status"], "BLOCKED", blocked)

        attempt = self.attempt_row()
        attempt_steps = [
            "NAVIGATE:COMPLETED", "DETECT_FORM:COMPLETED",
            "UPLOAD_RESUME:COMPLETED", "FILL_CONTACT:COMPLETED",
            "FILL_LOCATION:COMPLETED", "ANSWER_STANDARD:COMPLETED",
        ]
        history = read_attempt_history(self.store, "fixture", self.application_id)
        self.assertEqual(history["attempts"][0]["state"], "AUTH_REQUIRED")
        self.assertEqual(attempt["steps"], attempt_steps)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

        # Reopen the durable database/API, then read back and replay the
        # original submit-requesting ID. Replay must not reopen or rerun it.
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Reopen readback opened a browser")):
            reopened = self.detail()
            self.assertEqual(reopened["state"], "AUTH_REQUIRED")
            self.assertEqual(reopened["attempts"][0]["steps"], attempt_steps)
            self.assertEqual([row["category"] for row in reopened["review_blockers"]],
                             ["LOGIN"])
            self.assertEqual(self.request_id("reopen-review-barrier-143")["state"],
                             "BLOCKED")
            replay_blocked = self.client.post(mock_run_url, json={
                "submit": True,
                "request_id": "reopen-review-barrier-143",
            })
            self.assertEqual(replay_blocked.status_code, 202, replay_blocked.text)
            blocked_body = replay_blocked.json()
            self.assertEqual(blocked_body["operation_id"], barrier_operation_id)
            self.assertTrue(blocked_body["replayed"])
            self.assertEqual(blocked_body["state"], "BLOCKED")
            self.assertEqual(blocked_body["error_code"], "AUTH_REQUIRED")
            self.assertIs(blocked_body["external_submission_enabled"], False)
            self.assertEqual(self.apply_mock_count(), 1)
            self.assertEqual(self.store.count("application_attempts"), 1)
            # A stale worker redelivery of the replayed terminal operation is
            # refused before the adapter/browser boundary.
            with patch("workers.tasks.apply_mock",
                       side_effect=AssertionError("Replay reran the adapter")):
                rerun = execute_mounted_operation(
                    self.store, self.root, self.origin, barrier_operation_id)
            self.assertEqual(rerun["status"], "ALREADY_CLAIMED_OR_CAPACITY", rerun)
            self.assertEqual(self.store.application(self.application_id)["state"],
                             "AUTH_REQUIRED")
            self.assertEqual(self.apply_mock_count(), 1)
            self.assertEqual(self.store.count("application_attempts"), 1)
            self.assertEqual(
                read_attempt_history(self.store, "fixture", self.application_id),
                history,
            )
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            self.assertEqual(httpx.get(
                self.origin + f"/ats/receipts/{self.application_id}").json(),
                {"status": "not_found"})

        # Manual sign-in remains an explicit handoff and then uses only the
        # local fixture login form on the owned persistent profile.
        attempts_before = self.store.count("application_attempts")
        with patch("apps.api.manual_auth.open_mock_authentication",
                   return_value="MANUAL_AUTH_WINDOW_CLOSED") as open_window:
            signed_in = self.client.post(
                f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                json={"expected_attempt_id": attempt["id"]})
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        self.assertEqual(signed_in.json()["status"], "MANUAL_AUTH_WINDOW_CLOSED")
        open_window.assert_called_once()
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        self.assertEqual(self.store.count("application_attempts"), attempts_before)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

        profile = browser_profile_path(self.root / self.application_id)
        with owned_profile(profile), sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=True)
            try:
                page = context.new_page()
                page.goto(self.origin + f"/ats/login/{self.route['requisition']}")
                page.get_by_label("Fixture username", exact=True).fill("fixture-user")
                page.get_by_label("Fixture password", exact=True).fill(
                    "fixture-password")
                page.get_by_role("button", name="Sign in", exact=True).click()
                page.wait_for_url("**/ats/apply/**")
            finally:
                context.close()

        # Queue the explicit non-submitting resume, reopen the API before the
        # replay/worker boundary, then replay the same request ID.
        queued = self.client.post(mock_run_url, json={
            "submit": False,
            "request_id": "reopen-review-resume-143",
        })
        self.assertEqual(queued.status_code, 202, queued.text)
        queued_body = queued.json()
        self.assertFalse(queued_body["replayed"])
        self.assertEqual(queued_body["state"], "QUEUED")
        self.assertIs(queued_body["external_submission_enabled"], False)
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Resume replay opened a browser")):
            replay_resume = self.client.post(mock_run_url, json={
                "submit": False,
                "request_id": "reopen-review-resume-143",
            })
            self.assertEqual(replay_resume.status_code, 202, replay_resume.text)
            resumed_replay_body = replay_resume.json()
            self.assertEqual(resumed_replay_body["operation_id"],
                             queued_body["operation_id"])
            self.assertTrue(resumed_replay_body["replayed"])
            self.assertEqual(resumed_replay_body["state"], "QUEUED")
            self.assertIs(resumed_replay_body["external_submission_enabled"], False)
            lookup = self.request_id("reopen-review-resume-143")
            self.assertEqual(lookup["operation_id"], queued_body["operation_id"])
            self.assertEqual(lookup["state"], "QUEUED")
            self.assertIs(lookup["external_submission_enabled"], False)
            self.assertEqual(self.store.application(self.application_id)["state"],
                             "AUTH_REQUIRED")
            self.assertEqual(self.store.count("application_attempts"), attempts_before)

        resumed = execute_mounted_operation(
            self.store, self.root, self.origin, queued_body["operation_id"])
        self.assertEqual(resumed["status"], "COMPLETED", resumed)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "DRY_RUN_COMPLETE")
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 1, "submit": 0})
        self.assertEqual(httpx.get(
            self.origin + f"/ats/receipts/{self.application_id}").json(),
            {"status": "not_found"})

        # A final reopen/replay after completion keeps both durable receipts
        # and the original barrier history, and never reruns or submits.
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Final replay opened a browser")):
            final_detail = self.detail()
            self.assertEqual(final_detail["state"], "DRY_RUN_COMPLETE")
            self.assertEqual(len(final_detail["attempts"]), 2)
            final_history = read_attempt_history(
                self.store, "fixture", self.application_id)["attempts"]
            self.assertEqual(len(final_history), 2)
            self.assertEqual(
                next(row for row in final_history
                     if row["attempt_id"] == attempt["id"]),
                history["attempts"][0],
            )
            replay_completed = self.client.post(mock_run_url, json={
                "submit": False,
                "request_id": "reopen-review-resume-143",
            })
            self.assertEqual(replay_completed.status_code, 202,
                             replay_completed.text)
            completed_body = replay_completed.json()
            self.assertEqual(completed_body["operation_id"],
                             queued_body["operation_id"])
            self.assertTrue(completed_body["replayed"])
            self.assertEqual(completed_body["state"], "COMPLETED")
            self.assertIs(completed_body["external_submission_enabled"], False)
            self.assertEqual(self.request_id("reopen-review-barrier-143")["state"],
                             "BLOCKED")
            self.assertEqual(self.request_id("reopen-review-barrier-143")["error_code"],
                             "AUTH_REQUIRED")
            self.assertEqual(self.request_id("reopen-review-resume-143")["state"],
                             "COMPLETED")
            self.assertEqual(self.apply_mock_count(), 2)
            self.assertEqual(self.store.count("application_attempts"), 2)
            with patch("workers.tasks.apply_mock",
                       side_effect=AssertionError("Completed replay reran adapter")):
                rerun_completed = execute_mounted_operation(
                    self.store, self.root, self.origin, queued_body["operation_id"])
            self.assertEqual(rerun_completed["status"],
                             "ALREADY_CLAIMED_OR_CAPACITY", rerun_completed)
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                             {"review": 1, "submit": 0})
            self.assertEqual(
                read_attempt_history(self.store, "fixture", self.application_id)
                ["external_submission_enabled"],
                False,
            )

    def test_repeated_expiry_recovers_only_after_explicit_signin_and_resume(self):
        """A second expiry after a completed resume needs the same explicit recovery.

        Refs #143 (stays open). One mounted production flow covers: a submitting
        request stopping at the review-stage login barrier; an explicit rerun
        while sign-in is still required failing closed at the same barrier;
        explicit manual-auth handoff plus real headless fixture sign-in enabling
        a non-submitting resume; a second login expiry after clearing the owned
        profile session; and a second explicit sign-in/resume completing without
        submission. Every earlier attempt remains immutable across the cycles.
        """
        mock_run_url = (
            f"/profiles/fixture/applications/{self.application_id}/mock-run")
        expected_steps = [
            "NAVIGATE:COMPLETED", "DETECT_FORM:COMPLETED",
            "UPLOAD_RESUME:COMPLETED", "FILL_CONTACT:COMPLETED",
            "FILL_LOCATION:COMPLETED", "ANSWER_STANDARD:COMPLETED",
        ]

        # First submitting request stops at the review-stage login barrier.
        admitted = self.client.post(mock_run_url, json={
            "submit": True,
            "request_id": "cycle-initial-143",
        })
        self.assertEqual(admitted.status_code, 202, admitted.text)
        self.assertIs(admitted.json()["external_submission_enabled"], False)
        blocked = execute_mounted_operation(
            self.store, self.root, self.origin, admitted.json()["operation_id"])
        self.assertEqual(blocked["status"], "BLOCKED", blocked)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        first_attempt = self.attempt_row()
        self.assertEqual(first_attempt["state"], "AUTH_REQUIRED")
        self.assertEqual(first_attempt["steps"], expected_steps)
        first_history = read_attempt_history(self.store, "fixture", self.application_id)
        self.assertEqual(first_history["attempts"][0]["state"], "AUTH_REQUIRED")
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

        # A separate explicit resume before signing in stays at the barrier.
        early = self.client.post(mock_run_url, json={
            "submit": False,
            "request_id": "cycle-still-expired-143",
        })
        self.assertEqual(early.status_code, 202, early.text)
        self.assertFalse(early.json()["replayed"])
        blocked_again = execute_mounted_operation(
            self.store, self.root, self.origin, early.json()["operation_id"])
        self.assertEqual(blocked_again["status"], "BLOCKED", blocked_again)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        second_attempt = self.latest_attempt_row()
        self.assertEqual(second_attempt["state"], "AUTH_REQUIRED")
        self.assertEqual(second_attempt["steps"], expected_steps)
        self.assertNotEqual(second_attempt["id"], first_attempt["id"])
        history = read_attempt_history(self.store, "fixture", self.application_id)
        self.assertEqual(len(history["attempts"]), 2)
        self.assertEqual(
            next(row for row in history["attempts"]
                 if row["attempt_id"] == first_attempt["id"]),
            first_history["attempts"][0],
        )
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

        # Manual-auth handoff binds the newest stopped attempt and does not resume.
        with patch("apps.api.manual_auth.open_mock_authentication",
                   return_value="MANUAL_AUTH_WINDOW_CLOSED") as open_window:
            signed_in = self.client.post(
                f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                json={"expected_attempt_id": second_attempt["id"]})
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        self.assertEqual(signed_in.json(), {
            "status": "MANUAL_AUTH_WINDOW_CLOSED",
            "application_id": self.application_id,
            "attempt_id": second_attempt["id"],
        })
        open_window.assert_called_once()
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        self.assertEqual(self.store.count("application_attempts"), 2)

        # Real headless fixture sign-in on the owned profile allows one explicit
        # non-submitting resume to complete.
        self.sign_in_fixture_profile()
        resumed = self.client.post(mock_run_url, json={
            "submit": False,
            "request_id": "cycle-resumed-143",
        })
        self.assertEqual(resumed.status_code, 202, resumed.text)
        completed = execute_mounted_operation(
            self.store, self.root, self.origin, resumed.json()["operation_id"])
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "DRY_RUN_COMPLETE")
        self.assertEqual(self.store.count("application_attempts"), 3)
        resumed_history = read_attempt_history(
            self.store, "fixture", self.application_id)["attempts"]
        self.assertEqual(len(resumed_history), 3)
        for previous_id in (first_attempt["id"], second_attempt["id"]):
            self.assertEqual(
                next(row for row in resumed_history
                     if row["attempt_id"] == previous_id),
                next(row for row in history["attempts"]
                     if row["attempt_id"] == previous_id),
            )
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 1, "submit": 0})

        # Clearing the owned fixture session expires login again on the next
        # explicit dry-run resume; no submission or silent retry happens.
        self.clear_fixture_cookies()
        expired_again = self.client.post(mock_run_url, json={
            "submit": False,
            "request_id": "cycle-second-expiry-143",
        })
        self.assertEqual(expired_again.status_code, 202, expired_again.text)
        blocked_third = execute_mounted_operation(
            self.store, self.root, self.origin, expired_again.json()["operation_id"])
        self.assertEqual(blocked_third["status"], "BLOCKED", blocked_third)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        third_attempt = self.latest_attempt_row()
        self.assertEqual(third_attempt["state"], "AUTH_REQUIRED")
        self.assertEqual(third_attempt["steps"], expected_steps)
        self.assertEqual(self.store.count("application_attempts"), 4)
        before_recovery = read_attempt_history(
            self.store, "fixture", self.application_id)["attempts"]
        self.assertEqual(len(before_recovery), 4)
        for previous_id in (first_attempt["id"], second_attempt["id"]):
            self.assertEqual(
                next(row for row in before_recovery
                     if row["attempt_id"] == previous_id),
                next(row for row in history["attempts"]
                     if row["attempt_id"] == previous_id),
            )
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 1, "submit": 0})

        # The second manual-auth handoff binds the new stopped attempt; sign-in
        # and a separate explicit resume complete once more without submission.
        with patch("apps.api.manual_auth.open_mock_authentication",
                   return_value="MANUAL_AUTH_WINDOW_CLOSED") as open_window:
            signed_in_again = self.client.post(
                f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                json={"expected_attempt_id": third_attempt["id"]})
        self.assertEqual(signed_in_again.status_code, 200, signed_in_again.text)
        open_window.assert_called_once()
        self.assertEqual(
            open_window.call_args.kwargs["attempt_id"], third_attempt["id"])
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "AUTH_REQUIRED")
        self.sign_in_fixture_profile()
        recovered = self.client.post(mock_run_url, json={
            "submit": False,
            "request_id": "cycle-recovered-143",
        })
        self.assertEqual(recovered.status_code, 202, recovered.text)
        recovered_result = execute_mounted_operation(
            self.store, self.root, self.origin, recovered.json()["operation_id"])
        self.assertEqual(recovered_result["status"], "COMPLETED",
                         recovered_result)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "DRY_RUN_COMPLETE")
        self.assertEqual(self.store.count("application_attempts"), 5)
        final_history = read_attempt_history(
            self.store, "fixture", self.application_id)["attempts"]
        self.assertEqual(len(final_history), 5)
        for previous_id in (first_attempt["id"], second_attempt["id"]):
            self.assertEqual(
                next(row for row in final_history
                     if row["attempt_id"] == previous_id),
                next(row for row in history["attempts"]
                     if row["attempt_id"] == previous_id),
            )
        self.assertEqual(
            next(row for row in final_history
                 if row["attempt_id"] == third_attempt["id"]),
            next(row for row in before_recovery
                 if row["attempt_id"] == third_attempt["id"]),
        )
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 2, "submit": 0})
        self.assertEqual(httpx.get(
            self.origin + f"/ats/receipts/{self.application_id}").json(),
            {"status": "not_found"})

        # Final store/API reopen readback keeps every outcome and opens no browser.
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Cycle readback opened a browser")):
            detail = self.detail()
            self.assertEqual(detail["state"], "DRY_RUN_COMPLETE")
            self.assertEqual(len(detail["attempts"]), 5)
            expected_operations = {
                "cycle-initial-143": ("BLOCKED", "AUTH_REQUIRED"),
                "cycle-still-expired-143": ("BLOCKED", "AUTH_REQUIRED"),
                "cycle-resumed-143": ("COMPLETED", None),
                "cycle-second-expiry-143": ("BLOCKED", "AUTH_REQUIRED"),
                "cycle-recovered-143": ("COMPLETED", None),
            }
            for request_id, (state, error_code) in expected_operations.items():
                row = self.request_id(request_id)
                self.assertEqual(row["state"], state, request_id)
                self.assertEqual(row["error_code"], error_code, request_id)
                self.assertIs(row["external_submission_enabled"], False)
            self.assertEqual(
                read_attempt_history(self.store, "fixture", self.application_id)
                ["external_submission_enabled"],
                False,
            )
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                             {"review": 2, "submit": 0})


if __name__ == "__main__":
    unittest.main()
