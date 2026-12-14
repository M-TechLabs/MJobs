"""Mounted SQLite acceptance for selected-job, draft-only outreach."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from services.career_profile.networking_outreach import _job_fingerprint


ROOT = Path(__file__).resolve().parents[2]


def _profile(profile_id: str, name: str, email: str, facts: list[dict]) -> dict:
    return {
        "id": profile_id, "name": name, "email": email, "facts": copy.deepcopy(facts),
        "answers": [{
            "id": "synthetic-answer", "question": "What is your preferred contact?",
            "text": "Profile answer remains unchanged.", "source": "Synthetic profile fixture",
            "verified": True, "user_approved": True, "confidence": 100,
        }],
    }


class NetworkingOutreachMountedTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-networking-outreach-mount-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'networking.sqlite').as_posix()}"
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        config.set_main_option("sqlalchemy.url", self.database_url.replace("%", "%%"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(config, "head")

        selected = {
            "id": "approved-selected", "kind": "experience",
            "text": "Built synthetic systems; email outreach@example.test, visit https://private.example.test/path, or call +1 (415) 555-0123.",
            "source": "Synthetic reviewed profile record", "verified": True,
            "user_approved": True, "confidence": 96,
        }
        unselected = {
            "id": "approved-unselected", "kind": "skill",
            "text": "UNSELECTED_SYNTHETIC_FACT_MUST_NOT_LEAK", "source": "Synthetic profile record",
            "verified": True, "user_approved": True, "confidence": 91,
        }
        unapproved = {
            "id": "not-approved", "kind": "experience",
            "text": "UNAPPROVED_SYNTHETIC_FACT_MUST_NOT_LEAK", "source": "Synthetic profile record",
            "verified": True, "user_approved": False, "confidence": 99,
        }
        self.owner_profile = _profile(
            "outreach-owner", "Synthetic Outreach Owner", "owner@example.test",
            [selected, unselected, unapproved],
        )
        self.other_profile = _profile(
            "outreach-other", "Other Synthetic Owner", "other@example.test",
            [{"id": "foreign-approved", "kind": "skill", "text": "Foreign approved fact",
              "source": "Other synthetic fixture", "verified": True,
              "user_approved": True, "confidence": 94}],
        )
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.app = create_app(self.store, "http://127.0.0.1:1", self.root,
                              operation_mode="PERSONAL")
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.store.save_profile(copy.deepcopy(self.owner_profile))
        self.store.save_profile(copy.deepcopy(self.other_profile))
        self.answers_before = copy.deepcopy(self.store.profile("outreach-owner")["answers"])
        self.captured = self.client.post("/jobs/manual", json={
            "request_id": "networking-outreach-selected-job",
            "title": "Synthetic Software Engineer",
            "company": "Synthetic Employer",
            "description": "Build synthetic services. Contact hiring@example.test at https://private.example.test/job or +1 (212) 555-0188.",
            "application_url": "https://employer.example.test/jobs/synthetic-role",
            "profile_id": "outreach-owner",
        })
        self.assertEqual(self.captured.status_code, 201, self.captured.text)
        self.job = self.captured.json()["job"]
        self.job_id = self.job["id"]
        self.assertEqual(self.job["match"]["profile_version"],
                         self.store.profile("outreach-owner")["version"])
        self.assertEqual(self.store.count("applications"), 0)

    def _scope(self, profile_id="outreach-owner", job_id=None):
        path = f"/profiles/{profile_id}/jobs/{job_id or self.job_id}/networking-outreach-drafts"
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        return path, response.json()

    def _payload(self, snapshot, *, request_id, selected_fact_ids=None, fingerprint=None):
        return {
            "selected_fact_ids": selected_fact_ids or ["approved-selected"],
            "request_id": request_id,
            "expected_profile_version": snapshot["profile_version"],
            "expected_job_fingerprint": fingerprint or snapshot["job_fingerprint"],
        }

    def _assert_no_unrelated_state_change(self):
        self.assertEqual(self.store.count("applications"), 0)
        self.assertEqual(self.store.profile("outreach-owner")["answers"], self.answers_before)
        self.assertEqual(self.store.profile("outreach-other")["answers"],
                         self.other_profile["answers"])

    def test_mounted_drafts_bind_selected_fact_job_and_immutable_history(self):
        with patch("socket.create_connection", side_effect=AssertionError(
                "Networking outreach must not open external transports")):
            facts_response = self.client.get("/profiles/outreach-owner/networking-outreach-facts")
            self.assertEqual(facts_response.status_code, 200, facts_response.text)
            listed = facts_response.json()
            self.assertEqual(listed["profile_id"], "outreach-owner")
            self.assertEqual({row["fact_id"] for row in listed["facts"]},
                             {"approved-selected", "approved-unselected"})
            self.assertNotIn("not-approved", {row["fact_id"] for row in listed["facts"]})

            path, initial = self._scope()
            self.assertEqual(initial["profile_id"], "outreach-owner")
            self.assertEqual(initial["job_id"], self.job_id)
            self.assertEqual(initial["drafts"], [])
            current_job = self.store.job(self.job_id, "outreach-owner")
            self.assertEqual(current_job["company_name"], "Synthetic Employer")
            self.assertEqual(_job_fingerprint(current_job), initial["job_fingerprint"])
            first_payload = self._payload(initial, request_id="outreach-request-1")
            first_response = self.client.post(path, json=first_payload)
            self.assertEqual(first_response.status_code, 201, first_response.text)
            first = first_response.json()
            self.assertEqual(first["draft_version"], 1)
            self.assertEqual(first["profile_id"], "outreach-owner")
            self.assertEqual(first["job_id"], self.job_id)
            self.assertEqual(first["profile_version"], initial["profile_version"])
            self.assertEqual(first["job_fingerprint"], initial["job_fingerprint"])
            self.assertEqual(first["selected_fact_ids"], ["approved-selected"])
            self.assertEqual(first["source_refs"], [
                f"canonical_job:{self.job_id}:{initial['job_fingerprint']}",
                "career_fact:approved-selected",
            ])
            self.assertIn("Synthetic Software Engineer", first["subject"])
            self.assertIn("Synthetic Employer", first["subject"])
            self.assertEqual(first["contact_role_suggestions"], [
                "Recruiter", "Talent acquisition partner", "Hiring manager",
            ])
            self.assertTrue(first["draft_only"])
            self.assertFalse(first["sent"])
            for private_value in (
                "UNSELECTED_SYNTHETIC_FACT_MUST_NOT_LEAK",
                "UNAPPROVED_SYNTHETIC_FACT_MUST_NOT_LEAK",
                "outreach@example.test", "private.example.test", "415", "555-0123",
                "hiring@example.test", "212", "555-0188",
            ):
                self.assertNotIn(private_value, first["body"])
            self.assertIn("Built synthetic systems", first["body"])
            self.assertEqual(self.store.count("networking_outreach_drafts"), 1)

            replay = self.client.post(path, json=first_payload)
            self.assertEqual(replay.status_code, 201, replay.text)
            self.assertEqual(replay.json(), first)
            conflicting = self.client.post(path, json=self._payload(
                initial, request_id="outreach-request-1",
                selected_fact_ids=["approved-selected", "approved-unselected"],
            ))
            self.assertEqual(conflicting.status_code, 409, conflicting.text)
            self.assertEqual(conflicting.json()["detail"]["code"],
                             "NETWORKING_OUTREACH_IDEMPOTENCY_CONFLICT")

            second_response = self.client.post(path, json=self._payload(
                initial, request_id="outreach-request-2"))
            self.assertEqual(second_response.status_code, 201, second_response.text)
            second = second_response.json()
            self.assertEqual(second["draft_version"], 2)
            self.assertNotEqual(second["draft_id"], first["draft_id"])
            snapshot_after_second = self.client.get(path).json()
            self.assertEqual([row["draft_version"] for row in snapshot_after_second["drafts"]], [1, 2])
            exact = self.client.get(f"{path}/{first['draft_id']}")
            self.assertEqual(exact.status_code, 200, exact.text)
            self.assertEqual(exact.json(), first)

            unapproved = self.client.post(path, json=self._payload(
                initial, request_id="outreach-unapproved", selected_fact_ids=["not-approved"]))
            self.assertEqual(unapproved.status_code, 422, unapproved.text)
            self.assertEqual(unapproved.json()["detail"]["code"],
                             "NETWORKING_OUTREACH_FACT_NOT_APPROVED")
            missing_job = self.client.get(
                "/profiles/outreach-owner/jobs/missing-job/networking-outreach-drafts")
            self.assertEqual(missing_job.status_code, 404, missing_job.text)
            missing_draft = self.client.get(f"{path}/missing-draft")
            self.assertEqual(missing_draft.status_code, 404, missing_draft.text)

            foreign_snapshot = self.client.get(
                f"/profiles/outreach-other/jobs/{self.job_id}/networking-outreach-drafts")
            self.assertEqual(foreign_snapshot.status_code, 404, foreign_snapshot.text)
            self.assertEqual(foreign_snapshot.json()["detail"]["code"],
                             "NETWORKING_OUTREACH_JOB_NOT_SELECTED")

            stale_job = self.client.post(path, json=self._payload(
                initial, request_id="outreach-stale-job", fingerprint="0" * 64))
            self.assertEqual(stale_job.status_code, 409, stale_job.text)
            self.assertEqual(stale_job.json()["detail"]["code"],
                             "NETWORKING_OUTREACH_STALE_CONTEXT")

            edited = self.store.profile("outreach-owner")
            edited["name"] = "Synthetic Outreach Owner Updated"
            self.store.save_profile(edited, expected_version=edited["version"],
                                    require_expected_version=True)
            stale_profile = self.client.post(path, json=self._payload(
                initial, request_id="outreach-stale-profile"))
            self.assertEqual(stale_profile.status_code, 409, stale_profile.text)
            self.assertEqual(stale_profile.json()["detail"]["code"],
                             "NETWORKING_OUTREACH_STALE_CONTEXT")
            self.assertEqual(self.client.get(path).json()["drafts"],
                             snapshot_after_second["drafts"])
            self._assert_no_unrelated_state_change()

        self.client.close()
        self.store.engine.dispose()
        reopened = Store(self.database_url)
        self.store = reopened
        self.addCleanup(reopened.engine.dispose)
        reopened_app = create_app(reopened, "http://127.0.0.1:1", self.root,
                                  operation_mode="PERSONAL")
        reopened_client = TestClient(reopened_app)
        self.addCleanup(reopened_client.close)
        self.client = reopened_client
        reopened_path = (
            f"/profiles/outreach-owner/jobs/{self.job_id}/networking-outreach-drafts"
        )
        durable = reopened_client.get(reopened_path)
        self.assertEqual(durable.status_code, 200, durable.text)
        self.assertEqual([row["draft_version"] for row in durable.json()["drafts"]], [1, 2])
        historical = reopened_client.get(f"{reopened_path}/{first['draft_id']}")
        self.assertEqual(historical.status_code, 200, historical.text)
        self.assertEqual(historical.json(), first)
        self._assert_no_unrelated_state_change()


if __name__ == "__main__":
    unittest.main()
