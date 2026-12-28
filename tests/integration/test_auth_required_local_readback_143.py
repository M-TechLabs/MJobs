"""In-process production API readback/restart proof for AUTH_REQUIRED / #143.

The production fixture adapter enters the AUTH_REQUIRED barrier through its
sanctioned ephemeral fixture browser-session boundary with a faked Playwright
driver, so this test launches no Chromium and performs no native/profile or
external-network work (only the local synthetic fixture server is contacted).
It covers the straightforward local flow through the production API:
AUTH_REQUIRED readback with the LOGIN blocker, manual sign-in handoff without
an implicit retry, a separate non-submitting resume admission, and durable
readback after Store/API restart. Full browser execution and real provider
authentication remain covered elsewhere / NOT_RUN.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.attempt_history import read_attempt_history
from services.applications.mock_adapter import FixtureMockBrowserSession, apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class _AuthBarrierLocator:
    def __init__(self, selector):
        self._selector = selector

    def count(self):
        return 1 if self._selector == "[data-auth-required]" else 0


class _AuthBarrierPage:
    def __init__(self):
        self.goto_calls = []

    def set_default_timeout(self, _timeout_ms):
        return None

    def goto(self, url, **_kwargs):
        self.goto_calls.append(url)

    def locator(self, selector):
        return _AuthBarrierLocator(selector)


class _FakeContext:
    def __init__(self, page):
        self._page = page

    def route(self, _pattern, _handler):
        return None

    def new_page(self):
        return self._page

    def close(self):
        return None


class _FakeBrowser:
    def __init__(self, page):
        self._page = page

    def new_context(self, **_kwargs):
        return _FakeContext(self._page)

    def close(self):
        return None


class _FakePlaywright:
    def __init__(self, page):
        self._page = page
        self.chromium = self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def launch(self, **_kwargs):
        return _FakeBrowser(self._page)


class LocalAuthReadback143Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-auth-local-143-")
        self.root = Path(self.temp.name)
        self.database = self.root / "auth-local.db"
        self.database_url = f"sqlite:///{self.database.as_posix()}"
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
            connection.execute(m.routes.update().where(
                m.routes.c.id == route_id).values(
                    url=f"{self.origin}/ats/apply/{self.route['requisition']}?auth_expired=true"))
        record_mock_slot_reviews(self.store, self.application_id, self.origin)
        self.client = None

        page = _AuthBarrierPage()
        initial_request_id = "auth-local-initial-143"
        session = FixtureMockBrowserSession(
            operation_id=initial_request_id,
            application_id=self.application_id,
            profile_id="fixture",
            origin=self.origin,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
        )
        with patch("services.applications.mock_adapter.sync_playwright",
                   return_value=_FakePlaywright(page)):
            paused = apply_mock(
                self.store, self.application_id, self.origin, self.root,
                submit=True, request_id=initial_request_id,
                fixture_browser_session=session,
            )
        self.assertEqual(paused["state"], "AUTH_REQUIRED")
        self.assertEqual(page.goto_calls, [
            f"{self.origin}/ats/apply/{self.route['requisition']}?auth_expired=true"])
        self.client = TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE"))

    def tearDown(self):
        if self.client is not None:
            self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def restart(self):
        """Close the owned Store/API client and reopen the same SQLite file."""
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

    def assert_login_readback(self, detail, attempt_steps, documents):
        self.assertEqual(detail["state"], "AUTH_REQUIRED")
        self.assertIn("AUTH_REQUIRED", detail["trace"])
        self.assertIsNone(detail["confirmation"])
        self.assertEqual(detail["question_preflight"]["result"], "PASS")
        self.assertTrue(detail["question_preflight"]["is_current"])
        blockers = detail["review_blockers"]
        self.assertEqual([row["category"] for row in blockers], ["LOGIN"])
        self.assertEqual(blockers[0]["source"], "application_state")
        self.assertEqual(blockers[0]["persisted_codes"], ["AUTH_REQUIRED"])
        self.assertEqual(len(detail["attempts"]), 1)
        self.assertEqual(detail["attempts"][0]["state"], "AUTH_REQUIRED")
        self.assertEqual(detail["attempts"][0]["steps"], attempt_steps)
        self.assertEqual(self.documents(), documents)

    def test_auth_required_login_readback_restart_and_explicit_resume_admission(self):
        detail = self.detail()
        attempt = self.attempt_row()
        attempt_steps = ["NAVIGATE:COMPLETED", "DETECT_FORM:COMPLETED"]
        self.assertEqual(attempt["steps"], attempt_steps)
        documents = self.documents()
        history = read_attempt_history(self.store, "fixture", self.application_id)
        self.assertEqual(history["attempts"][0]["state"], "AUTH_REQUIRED")
        self.assertEqual(history["attempts"][0]["error_code"], "AUTH_REQUIRED")
        self.assertFalse(history["external_submission_enabled"])
        self.assert_login_readback(detail, attempt_steps, documents)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})
        self.assertEqual(httpx.get(
            self.origin + f"/ats/receipts/{self.application_id}").json(),
            {"status": "not_found"})

        # Reopen the durable database and API without a browser on the readback path.
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Readback/restart opened a browser")):
            restarted = self.detail()
            self.assert_login_readback(restarted, attempt_steps, documents)
            self.assertEqual(
                read_attempt_history(self.store, "fixture", self.application_id),
                history)
            foreign = self.client.get(
                f"/profiles/other/applications/{self.application_id}")
            self.assertEqual(foreign.status_code, 404)

            # Manual sign-in is an explicit handoff for the exact stopped attempt.
            before = self.store.application(self.application_id)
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
            self.assertEqual(open_window.call_args.kwargs["attempt_id"], attempt["id"])
            self.assertEqual(open_window.call_args.kwargs["mock_origin"], self.origin)
            self.assertEqual(Path(open_window.call_args.kwargs["output_dir"]), self.root)
            self.assertNotIn("mock_session", signed_in.text)
            self.assertNotIn("fixture-password", signed_in.text)
            self.assertNotIn("set-cookie", {key.lower() for key in signed_in.headers})
            self.assertEqual(self.store.application(self.application_id)["state"],
                             "AUTH_REQUIRED")
            self.assertEqual(self.store.application(self.application_id)["trace"],
                             before["trace"])
            self.assertEqual(self.store.count("application_attempts"), attempts_before)
            after_sign_in = self.detail()
            self.assert_login_readback(after_sign_in, attempt_steps, documents)

            # The explicit non-submitting resume is admitted separately and durably.
            mock_run_url = (
                f"/profiles/fixture/applications/{self.application_id}/mock-run")
            queued = self.client.post(mock_run_url, json={
                "submit": False, "request_id": "local-auth-resume-143"})
            self.assertEqual(queued.status_code, 202, queued.text)
            body = queued.json()
            self.assertEqual(body["state"], "QUEUED")
            self.assertFalse(body["replayed"])
            self.assertIs(body["external_submission_enabled"], False)
            replay = self.client.post(mock_run_url, json={
                "submit": False, "request_id": "local-auth-resume-143"})
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json()["operation_id"], body["operation_id"])
            self.assertTrue(replay.json()["replayed"])
            lookup = self.client.get(
                f"/profiles/fixture/applications/{self.application_id}"
                "/mock-runs/local-auth-resume-143")
            self.assertEqual(lookup.status_code, 200, lookup.text)
            self.assertEqual(lookup.json()["operation_id"], body["operation_id"])
            self.assertEqual(lookup.json()["state"], "QUEUED")
            self.assertIs(lookup.json()["external_submission_enabled"], False)
            self.assertEqual(self.store.application(self.application_id)["state"],
                             "AUTH_REQUIRED")
            self.assertEqual(
                self.store.count("application_attempts"), attempts_before)
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

        # The admitted resume and LOGIN readback survive another restart.
        self.restart()
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Restart readback opened a browser")):
            final_detail = self.detail()
            self.assert_login_readback(final_detail, attempt_steps, documents)
            final_lookup = self.client.get(
                f"/profiles/fixture/applications/{self.application_id}"
                "/mock-runs/local-auth-resume-143")
            self.assertEqual(final_lookup.status_code, 200, final_lookup.text)
            self.assertEqual(final_lookup.json()["operation_id"], body["operation_id"])
            self.assertEqual(final_lookup.json()["state"], "QUEUED")
            self.assertEqual(
                read_attempt_history(self.store, "fixture", self.application_id),
                history)
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})


if __name__ == "__main__":
    unittest.main()
