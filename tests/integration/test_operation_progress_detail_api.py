"""Dedicated profile-scoped detail read for one durable operation (MJ-REF-040)."""
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.operation_progress import (
    _PUBLIC_FIELDS, create_operation_progress_router,
)
from packages.persistence import models as m
from packages.persistence.store import Store, now


PROFILE = "profile-detail"
FOREIGN_PROFILE = "profile-foreign"
OPERATION = "operation-detail-1"
FOREIGN_OPERATION = "operation-foreign-1"
FOREIGN_BODY = {"detail": {"code": "OPERATION_NOT_FOUND"}}
PROFILE_BODY = {"detail": {"code": "OPERATION_PROFILE_NOT_FOUND"}}
# Fields the private row carries and the read must never return.
PRIVATE_FIELDS = (
    "params", "error", "recovery_metadata", "lease_expires_at",
    "attempt_count", "cancel_requested", "last_attempt_at", "dead_lettered_at",
)


def _profile(identifier):
    return {"id": identifier, "name": "Synthetic", "email": "synthetic@example.test",
            "version": "v1"}


def _operation(identifier, profile, state="RUNNING", progress=40):
    terminal = state in {"COMPLETED", "FAILED", "BLOCKED", "CANCELLED",
                         "DEAD_LETTERED", "DISCARDED"}
    return {
        "id": identifier, "kind": "PREPARE", "entity_id": profile,
        "params": {"profile_ids": [profile], "api_token": "SYNTHETIC_PRIVATE_TOKEN",
                   "resume_result": {"private": "SYNTHETIC_RESUME_RESULT"}},
        "state": state, "error": "SYNTHETIC_PRIVATE_ERROR", "updated_at": now(),
        "attempt_count": 2, "current_step": "FINALIZING", "progress": progress,
        "started_at": now(), "completed_at": now() if terminal else None,
        "retry_count": 1,
        "recovery_metadata": {"action": "RETRY", "reason_code": "NETWORK_ERROR",
                              "manual_auth_owner": "SYNTHETIC_PRIVATE_OWNER"},
        "cancel_requested": False, "lease_expires_at": "2099-01-01T00:00:00+00:00",
        "last_attempt_at": now(), "dead_lettered_at": None, "next_attempt_at": None,
        "discarded_at": None,
    }


class OperationProgressDetailApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-operation-detail-")
        self.store = Store(
            f"sqlite:///{(Path(self.directory.name) / 'detail.db').as_posix()}")
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.execute(m.profiles.insert(), [_profile(PROFILE), _profile(FOREIGN_PROFILE)])
            connection.execute(m.operations.insert(), [
                _operation(OPERATION, PROFILE),
                _operation(FOREIGN_OPERATION, FOREIGN_PROFILE),
            ])
        app = FastAPI()
        app.include_router(create_operation_progress_router(self.store))
        self.client = TestClient(app)
        self.path = f"/profiles/{PROFILE}/operations/{OPERATION}/progress"

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _snapshot(self):
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == OPERATION)).mappings().one()
            return {name: row[name] for name in (
                "state", "progress", "updated_at", "attempt_count", "retry_count",
                "lease_expires_at", "cancel_requested", "completed_at")}

    def test_detail_read_is_profile_scoped_and_allowlisted(self):
        before = self._snapshot()
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["operation_id"], OPERATION)
        self.assertEqual(body["state"], "RUNNING")
        self.assertEqual(set(body) - set(_PUBLIC_FIELDS), set())
        leaked = [name for name in PRIVATE_FIELDS
                  if name in body or "SYNTHETIC_PRIVATE" in str(body.get(name))
                  or "SYNTHETIC_RESUME_RESULT" in str(body.get(name))]
        self.assertEqual(leaked, [])
        serialized = response.text
        for marker in ("SYNTHETIC_PRIVATE_TOKEN", "SYNTHETIC_RESUME_RESULT",
                       "SYNTHETIC_PRIVATE_ERROR", "SYNTHETIC_PRIVATE_OWNER"):
            self.assertNotIn(marker, serialized)
        self.assertEqual(self._snapshot(), before)

    def test_foreign_unknown_and_malformed_ids_share_the_identical_404(self):
        foreign = self.client.get(
            f"/profiles/{PROFILE}/operations/{FOREIGN_OPERATION}/progress")
        unknown = self.client.get(
            f"/profiles/{PROFILE}/operations/operation-does-not-exist/progress")
        malformed = self.client.get(
            f"/profiles/{PROFILE}/operations/{'x' * 200}/progress")
        for response in (foreign, unknown, malformed):
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), FOREIGN_BODY)
        self.assertEqual({response.text for response in (foreign, unknown, malformed)},
                         {'{"detail":{"code":"OPERATION_NOT_FOUND"}}'})

    def test_detail_refusals_are_equivalent_for_profile_and_operation(self):
        """Missing profile, foreign operation and missing operation are identical."""
        missing = self.client.get(f"/profiles/no-such-profile/operations/{OPERATION}/progress")
        other = self.client.get(
            f"/profiles/{FOREIGN_PROFILE}/operations/{OPERATION}/progress")
        unknown = self.client.get(
            f"/profiles/{PROFILE}/operations/operation-does-not-exist/progress")
        malformed = self.client.get(
            f"/profiles/{PROFILE}/operations/{' ' * 3}/progress")
        self.assertEqual({response.status_code for response in
                          (missing, other, unknown, malformed)}, {404})
        # Exact raw bodies, not merely equal JSON: no ownership or profile
        # existence can be inferred from the detail endpoint.
        self.assertEqual({response.text for response in
                          (missing, other, unknown, malformed)},
                         {'{"detail":{"code":"OPERATION_NOT_FOUND"}}'})

    def test_legacy_list_missing_profile_response_is_unchanged(self):
        legacy = self.client.get("/profiles/no-such-profile/operations/progress")
        self.assertEqual(legacy.status_code, 404)
        self.assertEqual(legacy.json(), PROFILE_BODY)
        self.assertEqual(legacy.text, '{"detail":{"code":"OPERATION_PROFILE_NOT_FOUND"}}')
        # The list keeps its own legacy code even though the detail endpoint
        # deliberately collapses the same condition.
        self.assertNotEqual(
            legacy.text,
            self.client.get(
                f"/profiles/no-such-profile/operations/{OPERATION}/progress").text)

    def test_terminal_operation_is_reported_without_state_change(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert(), _operation(
                "operation-detail-complete", PROFILE, state="COMPLETED", progress=100))
        before = self._snapshot()
        response = self.client.get(
            f"/profiles/{PROFILE}/operations/operation-detail-complete/progress")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "COMPLETED")
        self.assertEqual(response.json()["progress"], 100)
        self.assertIsNotNone(response.json()["completed_at"])
        self.assertEqual(self._snapshot(), before)

    def test_list_contract_is_unchanged(self):
        response = self.client.get(f"/profiles/{PROFILE}/operations/progress")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"operations"})
        identifiers = {row["operation_id"] for row in body["operations"]}
        self.assertIn(OPERATION, identifiers)
        self.assertNotIn(FOREIGN_OPERATION, identifiers)
        for row in body["operations"]:
            self.assertEqual(set(row) - set(_PUBLIC_FIELDS), set())

    def test_router_exposes_the_detail_path(self):
        paths = {route.path for route in create_operation_progress_router(
            self.store).routes}
        self.assertIn("/profiles/{profile_id}/operations/{operation_id}/progress", paths)
        self.assertIn("/profiles/{profile_id}/operations/progress", paths)


if __name__ == "__main__":
    unittest.main()
