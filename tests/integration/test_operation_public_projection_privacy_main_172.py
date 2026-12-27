"""Synthetic private operation values stay out of legacy list and detail readback."""
from pathlib import Path
import json
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store


class OperationPublicProjectionPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-operation-public-projection-172-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'operations.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({
            "id": "fixture", "name": "Synthetic Operation Owner",
            "email": "synthetic-operation-172@example.test",
            "answers": [], "facts": [],
        })
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def test_normal_operations_list_and_detail_redact_synthetic_private_values(self):
        sentinel = "SYNTHETIC_PRIVATE_OPERATION_PROJECTION_172"
        operation_id = "operation-public-projection-172"
        configuration = {
            "schema_version": 1,
            "configuration_version": "sha256:" + "a" * 64,
            "document_policy": {
                "mode": "APPROVED_PROFILE_ONLY", "require_user_review": True,
            },
            "automation_policy": {
                "allow_scheduled_discovery": True, "require_user_review": True,
                "external_submission_enabled": False,
            },
            "limits": {"hourly": 1, "daily": 2, "company": 1},
        }
        safe_snapshot = {
            "id": "campaign-172",
            "name": "Synthetic campaign",
            "criteria": {
                "include_titles": ["Synthetic Engineer"],
                "campaign_configuration": configuration,
            },
            "source_ids": ["source-172"],
            "updated_at": "2026-12-27T00:00:00Z",
        }
        private_params = {
            "request_id": "request-172",
            "source_id": "source-172",
            "search_profile_id": "search-172",
            "profile_version": "v1",
            "api_token": sentinel + "_API_TOKEN",
            "browser_session": sentinel + "_BROWSER_SESSION",
            "raw_exception": sentinel + "_RAW_EXCEPTION",
            "resume_result": {"private": sentinel + "_RESUME_RESULT"},
            "campaign_snapshot": {
                **safe_snapshot,
                "private_snapshot_note": sentinel + "_SNAPSHOT",
                "criteria": {
                    **safe_snapshot["criteria"],
                    "private_criteria_note": sentinel + "_CRITERIA",
                    "campaign_configuration": {
                        **configuration,
                        "private_configuration_note": sentinel + "_CONFIGURATION",
                        "document_policy": {
                            **configuration["document_policy"],
                            "private_policy_note": sentinel + "_POLICY",
                        },
                    },
                },
            },
        }
        private_metadata = {
            "action": "RETRY",
            "reason_code": "NETWORK_ERROR",
            "private_note": sentinel + "_RECOVERY",
            "manual_auth_owner": {"private": sentinel + "_OWNER"},
        }
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id, kind="DISCOVER", entity_id="fixture",
                params=private_params, state="FAILED", error="NETWORK_ERROR",
                recovery_metadata=private_metadata,
                updated_at="2026-12-27T00:00:00Z", attempt_count=1,
                cancel_requested=False,
            ))
        with self.store.engine.connect() as connection:
            before = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

        detail = self.client.get(f"/operations/{operation_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertNotIn(sentinel, detail.text)
        detail_body = detail.json()
        self.assertEqual(detail_body["id"], operation_id)
        self.assertEqual(detail_body["state"], "FAILED")
        self.assertEqual(detail_body["error"], "NETWORK_ERROR")
        self.assertEqual(detail_body["params"], {
            "request_id": "request-172",
            "source_id": "source-172",
            "search_profile_id": "search-172",
            "profile_version": "v1",
            "campaign_snapshot": safe_snapshot,
        })
        self.assertEqual(detail_body["recovery_metadata"], {
            "action": "RETRY", "reason_code": "NETWORK_ERROR",
        })

        listing = self.client.get("/operations", params={"profile_id": "fixture"})
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertNotIn(sentinel, listing.text)
        listed = next(
            row for row in listing.json()["operations"] if row["id"] == operation_id
        )
        self.assertEqual(listed, detail_body)

        with self.store.engine.connect() as connection:
            after = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(after, before)
        self.assertIn(sentinel, json.dumps(after["params"], sort_keys=True))
        self.assertIn(sentinel, json.dumps(after["recovery_metadata"], sort_keys=True))


if __name__ == "__main__":
    unittest.main()
