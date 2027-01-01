"""True process-restart witness for normal review-caller auth declaration expiry.

Refs #143 (MJ-REQ-142, stays open). Extends the normal review-caller expiry
readback/recovery coverage with two separate child Python processes that open
the durable SQLite Store and mounted production API after the declaring process
exited. Uses an isolated synthetic Workday review identity only; no browser,
live provider, real credential, external network, desktop window, or external
submission is used.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration import test_application_form_review_flow as fixtures

BASE_TIME = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
OLD_REQUEST_ID = "normal-review-process-143"
RECOVERY_REQUEST_ID = "normal-review-process-recovery-143"
REPO_ROOT = Path(__file__).resolve().parents[2]

CHILD_SCRIPT = r'''
import hashlib
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store

PRIVATE_KEYS = ("cookies", "password", "access_token", "browser_profile")


def snapshot_application(store, application_id):
    application = store.application(application_id)
    fields = (
        "state", "trace", "route_id", "profile_version",
        "document_version", "fact_ids", "confirmation",
    )
    return {
        key: json.loads(json.dumps(application.get(key), default=str))
        for key in fields
    }


def audit_rows(store):
    with store.engine.connect() as connection:
        return [
            json.loads(json.dumps(dict(row), default=str))
            for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)
            ).mappings()
        ]


def audit_digest(rows):
    encoded = json.dumps(rows, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def assert_no_session_material(response):
    assert "set-cookie" not in {key.lower() for key in response.headers}
    for marker in (
        "mock_session", "cookies", "password", "access_token",
        "browser_profile", 'authenticated_session_available": true',
    ):
        assert marker not in response.text, marker


def readback(client, reviews_url, suffix, expected_state="QUEUED"):
    response = client.get(reviews_url + suffix)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == expected_state, body
    assert body["analysis"] is None, body
    assert body["error_code"] is None, body
    return response, body


def main():
    config = json.loads(
        Path(sys.argv[1]).read_text(encoding="utf-8")
    )
    root = Path(config["root"])
    store = Store(config["database_url"])
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        base_time = datetime.fromisoformat(config["base_time"])
        application_id = config["application_id"]
        review_id = config["review_id"]
        route_url = config["route_url"]
        reviews_url = (
            f"/profiles/fixture/applications/{application_id}/form-reviews"
        )

        def completion_url(review_operation_id=None):
            return (
                f"/profiles/fixture/applications/{application_id}/manual-auth"
                f"/reviews/{review_operation_id or review_id}/completion"
            )

        client = TestClient(create_app(
            store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        ))
        try:
            assert (
                snapshot_application(store, application_id)
                == config["expected_application"]
            )
            assert store.count("application_attempts") == 0
            assert config["expected_attempts"] == 0

            if config["phase"] == "active":
                before_audit = audit_digest(audit_rows(store))
                assert before_audit == config["expected_audit_digest"]
                with patch(
                    "services.applications.manual_auth._utc_now",
                    return_value=base_time + timedelta(seconds=1),
                ):
                    for suffix in (
                        f"/{config['request_id']}", "/latest",
                    ):
                        response, body = readback(client, reviews_url, suffix)
                        declaration = body["user_auth_declaration"]
                        assert declaration["status"] == "USER_DECLARED"
                        assert declaration["review_operation_id"] == review_id
                        assert declaration[
                            "authenticated_session_available"
                        ] is False
                        assert declaration["expires_at"] == (
                            base_time + timedelta(seconds=60)
                        ).isoformat()
                        assert_no_session_material(response)
                    active = client.get(completion_url())
                    assert active.status_code == 200, active.text
                    assert active.json()["status"] == "USER_DECLARED"
                    assert active.json()["expires_at"] == (
                        base_time + timedelta(seconds=60)
                    ).isoformat()
                    assert active.json()[
                        "authenticated_session_available"
                    ] is False
                    assert_no_session_material(active)
                after_audit = audit_digest(audit_rows(store))
                assert after_audit == before_audit
                assert (
                    snapshot_application(store, application_id)
                    == config["expected_application"]
                )
                assert store.count("application_attempts") == 0
                result = {
                    "phase": "active",
                    "pid": os.getpid(),
                    "active_readbacks": 2,
                    "audit_unchanged": True,
                    "application_unchanged": True,
                    "attempts": 0,
                }
            else:
                assert config["phase"] == "expired_recover"
                expired_at = base_time + timedelta(seconds=60)
                before_audit = audit_digest(audit_rows(store))
                assert before_audit == config["expected_audit_digest"]
                with patch(
                    "services.applications.manual_auth._utc_now",
                    return_value=expired_at,
                ):
                    for suffix in (
                        f"/{config['request_id']}", "/latest",
                    ):
                        response, body = readback(client, reviews_url, suffix)
                        assert body.get("user_auth_declaration") is None, body
                        assert_no_session_material(response)
                    expired_get = client.get(completion_url())
                    expired_put = client.put(
                        completion_url(), json=config["declaration_body"])
                for response in (expired_get, expired_put):
                    assert response.status_code == 409, response.text
                    assert response.json() == {
                        "detail": {"code": "AUTH_COMPLETION_EXPIRED"}
                    }, response.text
                    assert_no_session_material(response)
                assert audit_digest(audit_rows(store)) == before_audit
                assert (
                    snapshot_application(store, application_id)
                    == config["expected_application"]
                )
                assert store.count("application_attempts") == 0

                with patch(
                    "services.applications.manual_auth._utc_now",
                    return_value=expired_at,
                ):
                    new_review = client.post(reviews_url, json={
                        "request_id": config["recovery_request_id"],
                    })
                    assert new_review.status_code == 202, new_review.text
                    new_review_id = new_review.json()["operation_id"]
                    assert new_review_id != review_id
                    response, latest_before = readback(
                        client, reviews_url, "/latest")
                    assert latest_before["request_id"] == (
                        config["recovery_request_id"])
                    assert latest_before.get("user_auth_declaration") is None
                    assert_no_session_material(response)
                    new_declared = client.put(
                        completion_url(new_review_id),
                        json=config["declaration_body"],
                    )
                    assert new_declared.status_code == 200, new_declared.text
                    new_body = new_declared.json()
                    assert new_body["status"] == "USER_DECLARED"
                    assert new_body["review_operation_id"] == new_review_id
                    assert new_body["authenticated_session_available"] is False
                    assert new_body["expires_at"] == (
                        expired_at + timedelta(seconds=60)
                    ).isoformat()
                    assert_no_session_material(new_declared)
                    response, latest = readback(
                        client, reviews_url, "/latest")
                    assert latest["request_id"] == (
                        config["recovery_request_id"])
                    assert latest["user_auth_declaration"][
                        "review_operation_id"
                    ] == new_review_id
                    assert_no_session_material(response)
                    response, old_exact = readback(
                        client, reviews_url, f"/{config['request_id']}")
                    assert old_exact.get("user_auth_declaration") is None
                    assert_no_session_material(response)
                    old_get = client.get(completion_url())
                    assert old_get.status_code == 409, old_get.text
                    assert old_get.json() == {
                        "detail": {"code": "AUTH_COMPLETION_EXPIRED"}
                    }
                    assert_no_session_material(old_get)
                    new_get = client.get(completion_url(new_review_id))
                    assert new_get.status_code == 200, new_get.text
                    assert new_get.json()["status"] == "USER_DECLARED"
                    assert_no_session_material(new_get)

                assert (
                    snapshot_application(store, application_id)
                    == config["expected_application"]
                )
                assert store.count("application_attempts") == 0
                assert store.application(application_id)["confirmation"] is None
                with store.engine.connect() as connection:
                    declarations = list(connection.execute(
                        select(m.audit.c.payload).where(
                            m.audit.c.entity_id == application_id,
                            m.audit.c.action == "USER_AUTH_COMPLETION_DECLARED",
                        )
                    ).scalars())
                assert len(declarations) == 2, len(declarations)
                serialized = json.dumps(declarations)
                for private_key in PRIVATE_KEYS:
                    assert private_key not in serialized, private_key
                result = {
                    "phase": "expired_recover",
                    "pid": os.getpid(),
                    "expired_statuses": [
                        expired_get.status_code,
                        expired_put.status_code,
                    ],
                    "new_review_id": new_review_id,
                    "declaration_status": new_body["status"],
                    "declaration_expires_at": new_body["expires_at"],
                    "old_refused": old_get.json(),
                    "declarations": len(declarations),
                    "audit_unchanged_before_recovery": True,
                    "application_unchanged": True,
                    "attempts": 0,
                }
            Path(config["result_path"]).write_text(
                json.dumps(result, sort_keys=True), encoding="utf-8",
            )
        finally:
            client.close()
    finally:
        store.engine.dispose()


if __name__ == "__main__":
    main()
'''


def audit_digest(store):
    with store.engine.connect() as connection:
        rows = [
            json.loads(json.dumps(dict(row), default=str))
            for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)
            ).mappings()
        ]
    encoded = json.dumps(rows, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def snapshot_application(store, application_id):
    application = store.application(application_id)
    fields = (
        "state", "trace", "route_id", "profile_version",
        "document_version", "fact_ids", "confirmation",
    )
    return {
        key: json.loads(json.dumps(application.get(key), default=str))
        for key in fields
    }


class NormalReviewExpiryProcessRestart143Tests(unittest.TestCase):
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

    def tearDown(self):
        if getattr(self, "client", None) is not None:
            self.client.close()
            self.client = None
        if getattr(self, "store", None) is not None:
            self.store.engine.dispose()
        if getattr(self, "temp", None) is not None:
            self.temp.cleanup()

    def reviews_url(self):
        return (
            f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        )

    def completion_url(self, review_id=None):
        return (
            f"/profiles/fixture/applications/{self.application_id}"
            f"/manual-auth/reviews/{review_id or self.review_id}/completion"
        )

    def close_local(self):
        if getattr(self, "client", None) is not None:
            self.client.close()
            self.client = None
        self.store.engine.dispose()

    def reopen_local(self):
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def run_child(self, phase, expected_application, expected_audit_digest):
        result_path = self.root / f"child-{phase}-result.json"
        config = {
            "phase": phase,
            "database_url": self.database_url,
            "root": str(self.root),
            "application_id": self.application_id,
            "review_id": self.review_id,
            "request_id": OLD_REQUEST_ID,
            "recovery_request_id": RECOVERY_REQUEST_ID,
            "route_url": self.route_url,
            "base_time": BASE_TIME.isoformat(),
            "declaration_body": self.body,
            "expected_application": expected_application,
            "expected_attempts": 0,
            "expected_audit_digest": expected_audit_digest,
            "result_path": str(result_path),
        }
        config_path = self.root / f"child-{phase}-config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUTF8"] = "1"
        completed = subprocess.run(
            [sys.executable, "-c", CHILD_SCRIPT, str(config_path)],
            cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
            timeout=120,
        )
        self.assertEqual(
            completed.returncode, 0,
            f"child {phase} failed:\nstdout={completed.stdout}\n"
            f"stderr={completed.stderr}",
        )
        return json.loads(result_path.read_text(encoding="utf-8"))

    def assert_no_session_material(self, response):
        self.assertNotIn("set-cookie", {key.lower() for key in response.headers})
        for marker in (
            "mock_session", "cookies", "password", "access_token",
            "browser_profile", 'authenticated_session_available": true',
        ):
            self.assertNotIn(marker, response.text)

    def test_real_process_restart_keeps_expiry_refusal_and_fresh_review_recovers(self):
        expected_application = snapshot_application(
            self.store, self.application_id)
        self.assertEqual(self.store.count("application_attempts"), 0)
        with patch("services.applications.manual_auth._utc_now",
                   return_value=BASE_TIME):
            declared = self.client.put(self.completion_url(), json=self.body)
        self.assertEqual(declared.status_code, 200, declared.text)
        self.assertEqual(declared.json()["status"], "USER_DECLARED")
        self.assertIs(
            declared.json()["authenticated_session_available"], False)
        self.assertEqual(
            declared.json()["expires_at"],
            (BASE_TIME + timedelta(seconds=60)).isoformat(),
        )
        self.assert_no_session_material(declared)
        expected_audit_digest = audit_digest(self.store)
        expected_application = snapshot_application(
            self.store, self.application_id)

        # First real process restart: the declaration is still active and
        # readable with bounded metadata only, with no mutation.
        self.close_local()
        active = self.run_child(
            "active", expected_application, expected_audit_digest)
        self.assertEqual(active["phase"], "active")
        self.assertNotEqual(active["pid"], os.getpid())
        self.assertEqual(active["active_readbacks"], 2)
        self.assertTrue(active["audit_unchanged"])
        self.assertTrue(active["application_unchanged"])
        self.assertEqual(active["attempts"], 0)
        self.reopen_local()
        self.assertEqual(
            snapshot_application(self.store, self.application_id),
            expected_application,
        )
        self.assertEqual(audit_digest(self.store), expected_audit_digest)
        self.assertEqual(self.store.count("application_attempts"), 0)

        # Second real process restart at the exact expiry boundary: the
        # declaration is hidden and refused across completion GET/PUT, audit and
        # application state remain unchanged, then an explicit fresh review
        # request and declaration recover readback.
        self.close_local()
        expired = self.run_child(
            "expired_recover", expected_application, expected_audit_digest)
        self.assertEqual(expired["phase"], "expired_recover")
        self.assertNotEqual(expired["pid"], os.getpid())
        self.assertNotEqual(expired["pid"], active["pid"])
        self.assertEqual(expired["expired_statuses"], [409, 409])
        self.assertEqual(expired["declaration_status"], "USER_DECLARED")
        self.assertEqual(
            expired["declaration_expires_at"],
            (BASE_TIME + timedelta(seconds=120)).isoformat(),
        )
        self.assertEqual(
            expired["old_refused"],
            {"detail": {"code": "AUTH_COMPLETION_EXPIRED"}},
        )
        self.assertEqual(expired["declarations"], 2)
        self.assertTrue(expired["audit_unchanged_before_recovery"])
        self.assertTrue(expired["application_unchanged"])
        self.assertEqual(expired["attempts"], 0)

        # Parent process reopens the durable store/API after both child
        # processes exited and confirms final readback and preservation.
        self.reopen_local()
        with patch("services.applications.manual_auth._utc_now",
                   return_value=BASE_TIME + timedelta(seconds=61)):
            old_exact = self.client.get(
                self.reviews_url() + f"/{OLD_REQUEST_ID}")
            self.assertEqual(old_exact.status_code, 200, old_exact.text)
            self.assertIsNone(old_exact.json()["user_auth_declaration"])
            self.assert_no_session_material(old_exact)
            latest = self.client.get(self.reviews_url() + "/latest")
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(
                latest.json()["request_id"], RECOVERY_REQUEST_ID)
            self.assertEqual(
                latest.json()["user_auth_declaration"]["review_operation_id"],
                expired["new_review_id"],
            )
            self.assertEqual(
                latest.json()["user_auth_declaration"]["expires_at"],
                (BASE_TIME + timedelta(seconds=120)).isoformat(),
            )
            self.assert_no_session_material(latest)
            old_get = self.client.get(self.completion_url())
            self.assertEqual(old_get.status_code, 409, old_get.text)
            self.assertEqual(old_get.json(),
                             {"detail": {"code": "AUTH_COMPLETION_EXPIRED"}})
            self.assert_no_session_material(old_get)
            new_get = self.client.get(
                self.completion_url(expired["new_review_id"]))
            self.assertEqual(new_get.status_code, 200, new_get.text)
            self.assertEqual(new_get.json()["status"], "USER_DECLARED")
            self.assert_no_session_material(new_get)
        self.assertEqual(
            snapshot_application(self.store, self.application_id),
            expected_application,
        )
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertIsNone(self.store.application(self.application_id)["confirmation"])
        with self.store.engine.connect() as connection:
            declarations = list(connection.execute(
                select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == "USER_AUTH_COMPLETION_DECLARED",
                )
            ).scalars())
        self.assertEqual(len(declarations), 2)
        serialized = json.dumps(declarations)
        for private_key in ("cookies", "password", "access_token", "browser_profile"):
            self.assertNotIn(private_key, serialized)


if __name__ == "__main__":
    unittest.main()
