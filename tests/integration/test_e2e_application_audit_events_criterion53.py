"""Criterion 53: confirmation reconciliation remains visible in Activity."""

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.confirmation_recovery import ACTION, reconcile_confirmation
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class ApplicationAuditEventsCriterion53Tests(unittest.TestCase):
    def test_confirmation_check_survives_reopen_as_safe_scoped_activity(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-criterion53-audit-") as directory:
            root = Path(directory)
            database = root / "criterion53.db"
            store = Store(f"sqlite:///{database.as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({
                **PROFILE,
                "id": "other-profile",
                "name": "Other Private Person",
                "email": "other-private@example.invalid",
            })

            with fixture_server() as origin:
                discover(store, origin, "fixture")
                discover(store, origin, "other-profile")
                fixture_application = prepare(
                    store, store.jobs("fixture")[0]["id"], "fixture", root,
                )
                other_application = prepare(
                    store, store.jobs("other-profile")[0]["id"], "other-profile", root,
                )
                store.transition(fixture_application, ["PREPARED"], "FILLING", "NAVIGATE")
                store.transition(
                    fixture_application, ["FILLING"], "READY_TO_SUBMIT", "VALIDATE")
                store.transition(
                    fixture_application, ["READY_TO_SUBMIT"], "SUBMITTING", "SUBMIT")
                store.transition(
                    fixture_application, ["SUBMITTING"], "SUBMISSION_UNCONFIRMED")
                store.transition(other_application, ["PREPARED"], "FILLING", "NAVIGATE")
                store.transition(
                    other_application, ["FILLING"], "READY_TO_SUBMIT", "VALIDATE")
                store.transition(
                    other_application, ["READY_TO_SUBMIT"], "SUBMITTING", "SUBMIT")
                store.transition(
                    other_application, ["SUBMITTING"], "SUBMISSION_UNCONFIRMED")

                private_request_id = "criterion53-private-token"
                result = reconcile_confirmation(
                    store,
                    "fixture",
                    fixture_application,
                    origin,
                    private_request_id,
                    operation_mode="FIXTURE",
                )
                replay = reconcile_confirmation(
                    store,
                    "fixture",
                    fixture_application,
                    origin,
                    private_request_id,
                    operation_mode="FIXTURE",
                )

            self.assertEqual(result["status"], "NO_VERIFIED_RECEIPT")
            self.assertEqual(replay, {**result, "replayed": True})
            with store.engine.connect() as connection:
                rows = connection.execute(select(
                    m.audit.c.id, m.audit.c.entity_id, m.audit.c.action,
                ).where(m.audit.c.action == ACTION)).mappings().all()
            self.assertEqual(rows, [{
                "id": result["check_id"],
                "entity_id": fixture_application,
                "action": ACTION,
            }])
            store.engine.dispose()

            reopened = Store(f"sqlite:///{database.as_posix()}")
            client = TestClient(create_app(
                reopened,
                "http://127.0.0.1:1",
                root,
                "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            ), raise_server_exceptions=False)
            try:
                response = client.get("/profiles/fixture/audit-history")
                self.assertEqual(response.status_code, 200, response.text)
                events = response.json()["events"]
                confirmation_events = [
                    event for event in events
                    if event["type"] == "APPLICATION_CONFIRMATION_CHECKED"
                ]
                self.assertEqual(len(confirmation_events), 1, response.text)
                event = confirmation_events[0]
                self.assertEqual(event, {
                    "id": result["check_id"],
                    "type": "APPLICATION_CONFIRMATION_CHECKED",
                    "summary": "Confirmation check found no verified receipt",
                    "subject": "Historical details not recorded",
                    "company": "",
                    "timestamp": result["checked_at"],
                    "application_id": fixture_application,
                })
                self.assertEqual(
                    [(row["timestamp"], row["id"]) for row in events],
                    sorted(
                        ((row["timestamp"], row["id"]) for row in events),
                        reverse=True,
                    ),
                )
                self.assertEqual(
                    set(event),
                    {"id", "type", "summary", "subject", "company", "timestamp", "application_id"},
                )

                other = client.get("/profiles/other-profile/audit-history")
                self.assertEqual(other.status_code, 200, other.text)
                self.assertFalse(any(
                    row["id"] == result["check_id"]
                    or row["type"] == "APPLICATION_CONFIRMATION_CHECKED"
                    for row in other.json()["events"]
                ))

                for private in (
                    PROFILE["name"],
                    PROFILE["email"],
                    "Other Private Person",
                    "other-private@example.invalid",
                    private_request_id,
                    origin,
                    other_application,
                    ACTION,
                    "route_identity",
                    "provider_receipt_verified",
                ):
                    self.assertNotIn(private, response.text)
                # Only the validated attribution field may expose the owned ID;
                # labels and summaries remain free of internal identifiers.
                self.assertEqual(
                    {row["application_id"] for row in events if "application_id" in row},
                    {fixture_application},
                )
                without_attribution = [
                    {key: value for key, value in row.items() if key != "application_id"}
                    for row in events
                ]
                self.assertNotIn(fixture_application, json.dumps(without_attribution))

                for malformed_status, private_marker in (
                    (["criterion53-list-secret"], "criterion53-list-secret"),
                    ({"private": "criterion53-object-secret"},
                     "criterion53-object-secret"),
                ):
                    with self.subTest(malformed_status=type(malformed_status).__name__):
                        with reopened.engine.begin() as connection:
                            connection.execute(update(m.audit).where(
                                m.audit.c.id == result["check_id"],
                            ).values(payload={
                                "schema_version": 1,
                                "result": {"status": malformed_status},
                                "application_id": other_application,
                            }))
                        malformed_response = client.get("/profiles/fixture/audit-history")
                        self.assertEqual(
                            malformed_response.status_code, 200, malformed_response.text,
                        )
                        malformed_events = [
                            row for row in malformed_response.json()["events"]
                            if row["type"] == "APPLICATION_CONFIRMATION_CHECKED"
                        ]
                        self.assertEqual(len(malformed_events), 1, malformed_response.text)
                        self.assertEqual(
                            malformed_events[0]["summary"],
                            "Application confirmation checked",
                        )
                        self.assertNotIn(private_marker, malformed_response.text)
                        self.assertEqual(
                            malformed_events[0]["application_id"], fixture_application,
                        )
                        self.assertNotIn(other_application, malformed_response.text)
            finally:
                client.close()
                reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
