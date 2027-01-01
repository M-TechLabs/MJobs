"""Normal review-caller expiry readback and fresh-review recovery for #143.

Refs #143 (MJ-REQ-142). Uses the mounted production API and an isolated
synthetic SQLite Workday review/application identity only. No browser, live
provider, real credential, external network or external submission is used.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration import test_application_form_review_flow as fixtures

BASE_TIME = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
OLD_REQUEST_ID = "normal-reviewer-143"
RECOVERY_REQUEST_ID = "normal-reviewer-recovery-143"


class NormalReviewCallerExpiry143Tests(unittest.TestCase):
    tearDown = fixtures.ApplicationFormReviewFlowTests.tearDown
    _new_store = fixtures.ApplicationFormReviewFlowTests._new_store

    def setUp(self):
        fixtures.ApplicationFormReviewFlowTests.setUp(self)
        self.route_url = (
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/US/Engineer_R1"
        )
        self.application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.application["route_id"],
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
        return (
            f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        )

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

    def assert_review_readback(self, suffix, expected_state="QUEUED"):
        response = self.client.get(self.reviews_url() + suffix)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["state"], expected_state)
        self.assertIsNone(body["analysis"])
        self.assertIsNone(body["error_code"])
        return response, body

    def test_expired_declaration_is_hidden_and_fresh_review_recovers_readback(self):
        before_application = self.store.application(self.application_id)
        before_attempts = self.store.count("application_attempts")
        with patch("services.applications.manual_auth._utc_now",
                   return_value=BASE_TIME):
            declared = self.client.put(self.completion_url(), json=self.body)
        self.assertEqual(declared.status_code, 200, declared.text)
        self.assertEqual(declared.json()["status"], "USER_DECLARED")
        self.assertIs(declared.json()["authenticated_session_available"], False)
        self.assertEqual(
            declared.json()["expires_at"],
            (BASE_TIME + timedelta(seconds=60)).isoformat(),
        )
        self.assert_no_session_material(declared)

        # While active, the exact and latest normal review readbacks surface
        # only bounded metadata and never change the review or application.
        with patch("services.applications.manual_auth._utc_now",
                   return_value=BASE_TIME + timedelta(seconds=1)):
            for suffix in (f"/{OLD_REQUEST_ID}", "/latest"):
                response, body = self.assert_review_readback(suffix)
                declaration = body["user_auth_declaration"]
                self.assertEqual(declaration["status"], "USER_DECLARED")
                self.assertEqual(declaration["review_operation_id"], self.review_id)
                self.assertIs(declaration["authenticated_session_available"], False)
                self.assertEqual(
                    declaration["expires_at"],
                    (BASE_TIME + timedelta(seconds=60)).isoformat(),
                )
                self.assert_no_session_material(response)
        self.assert_seed_unchanged(before_application, before_attempts)

        # At the exact expiry boundary the declaration disappears from both
        # normal review reads and completion GET/PUT refuse without mutation.
        expired_at = BASE_TIME + timedelta(seconds=60)
        audit_before = self.audit_rows()
        with patch("services.applications.manual_auth._utc_now",
                   return_value=expired_at):
            readbacks = [
                self.assert_review_readback(f"/{OLD_REQUEST_ID}"),
                self.assert_review_readback("/latest"),
            ]
            for response, body in readbacks:
                self.assertIsNone(body["user_auth_declaration"])
                self.assert_no_session_material(response)
            expired_get = self.client.get(self.completion_url())
            expired_put = self.client.put(self.completion_url(), json={
                **self.body, "expires_in_seconds": 900,
            })
        for response in (expired_get, expired_put):
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(
                response.json(), {"detail": {"code": "AUTH_COMPLETION_EXPIRED"}})
            self.assert_no_session_material(response)
        self.assertEqual(self.audit_rows(), audit_before)
        self.assert_seed_unchanged(before_application, before_attempts)

        # Reopening the durable store preserves both refusal and hidden readback.
        self.reopen()
        with patch("services.applications.manual_auth._utc_now",
                   return_value=expired_at):
            for suffix in (f"/{OLD_REQUEST_ID}", "/latest"):
                response, body = self.assert_review_readback(suffix)
                self.assertIsNone(body["user_auth_declaration"])
                self.assert_no_session_material(response)
            reopened_get = self.client.get(self.completion_url())
            reopened_put = self.client.put(self.completion_url(), json=self.body)
        for response in (reopened_get, reopened_put):
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(
                response.json(), {"detail": {"code": "AUTH_COMPLETION_EXPIRED"}})
        self.assertEqual(self.audit_rows(), audit_before)
        self.assert_seed_unchanged(before_application, before_attempts)

        # A fresh normal review request is the explicit recovery path: the old
        # expired declaration stays hidden while the new review can be declared.
        with patch("services.applications.manual_auth._utc_now",
                   return_value=expired_at):
            new_review = self.client.post(self.reviews_url(), json={
                "request_id": RECOVERY_REQUEST_ID,
            })
            self.assertEqual(new_review.status_code, 202, new_review.text)
            new_review_id = new_review.json()["operation_id"]
            self.assertNotEqual(new_review_id, self.review_id)
            _response, latest_before = self.assert_review_readback("/latest")
            self.assertIsNone(latest_before["user_auth_declaration"])
            new_declared = self.client.put(
                self.completion_url(new_review_id), json=self.body)
            self.assertEqual(new_declared.status_code, 200, new_declared.text)
            new_declaration = new_declared.json()
            self.assertEqual(new_declaration["status"], "USER_DECLARED")
            self.assertEqual(
                new_declaration["review_operation_id"], new_review_id)
            self.assertIs(
                new_declaration["authenticated_session_available"], False)
            self.assertEqual(
                new_declaration["expires_at"],
                (expired_at + timedelta(seconds=60)).isoformat(),
            )
            self.assert_no_session_material(new_declared)

            response, latest = self.assert_review_readback("/latest")
            self.assertEqual(latest["request_id"], RECOVERY_REQUEST_ID)
            self.assertEqual(
                latest["user_auth_declaration"]["review_operation_id"],
                new_review_id,
            )
            self.assertEqual(
                latest["user_auth_declaration"]["expires_at"],
                (expired_at + timedelta(seconds=60)).isoformat(),
            )
            self.assert_no_session_material(response)
            old_response, old_review = self.assert_review_readback(
                f"/{OLD_REQUEST_ID}")
            self.assertIsNone(old_review["user_auth_declaration"])
            self.assert_no_session_material(old_response)
            old_completion = self.client.get(self.completion_url())
            self.assertEqual(old_completion.status_code, 409,
                             old_completion.text)
            self.assertEqual(
                old_completion.json(),
                {"detail": {"code": "AUTH_COMPLETION_EXPIRED"}},
            )

        # No application attempt or submission was created by either review or
        # by declaration/expiry/recovery; the original progress is unchanged.
        self.assert_seed_unchanged(before_application, before_attempts)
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

    def audit_rows(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.audit).order_by(
                m.audit.c.id)).mappings()]

    def assert_seed_unchanged(self, before_application, before_attempts):
        current = self.store.application(self.application_id)
        self.assertEqual(current["state"], before_application["state"])
        self.assertEqual(current["trace"], before_application["trace"])
        self.assertEqual(current["route_id"], before_application["route_id"])
        self.assertEqual(current["profile_version"],
                         before_application["profile_version"])
        self.assertEqual(current["document_version"],
                         before_application["document_version"])
        self.assertEqual(current["fact_ids"], before_application["fact_ids"])
        self.assertIsNone(current["confirmation"])
        self.assertEqual(self.store.count("application_attempts"), before_attempts)


if __name__ == "__main__":
    unittest.main()
