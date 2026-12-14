"""Connected, in-process API tests for manual capture profile-scoped matching (#113 / MJ-REQ-112)."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


class ManualCaptureMatching113Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-manual-match-113-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'jobs.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(
            PROFILE,
            id="skilled-profile",
            name="Skilled Synthetic",
            email="skilled@example.test",
            facts=[{
                "id": "fact-python",
                "kind": "skill",
                "text": "Python",
                "source": "Synthetic resume entry",
                "verified": True,
                "user_approved": True,
                "confidence": 95,
            }],
        ))
        self.store.save_profile(dict(
            PROFILE,
            id="other-profile",
            name="Other Synthetic",
            email="other@example.test",
            facts=[{
                "id": "fact-other-python",
                "kind": "skill",
                "text": "Python",
                "source": "Synthetic resume entry",
                "verified": True,
                "user_approved": True,
                "confidence": 95,
            }],
        ))
        self.store.save_profile(dict(
            PROFILE,
            id="empty-facts-profile",
            name="No Facts Synthetic",
            email="nofacts@example.test",
            facts=[],
        ))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _payload(self, request_id, **overrides):
        base = {
            "request_id": request_id,
            "title": "Backend Engineer",
            "company": "Synthetic Co",
            "description": "Required skills: Python",
            "reference_url": f"https://jobs.example.test/{request_id}",
        }
        base.update(overrides)
        return base

    def _match_rows(self, job_id, profile_id=None):
        with self.store.engine.connect() as connection:
            stmt = select(m.matches).where(m.matches.c.job_id == job_id)
            if profile_id is not None:
                stmt = stmt.where(m.matches.c.profile_id == profile_id)
            return [dict(row) for row in connection.execute(stmt).mappings()]

    def test_manual_capture_with_profile_scores_approved_skill_and_reads_back(self):
        response = self.client.post(
            "/jobs/manual",
            json=self._payload("req-113-skilled", profile_id="skilled-profile"),
        )
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertTrue(body["created"])
        job = body["job"]
        self.assertIsNotNone(job["match"])
        self.assertGreater(job["match"]["score"], 0)
        self.assertIn("Python", job["match"]["components"]["matched"])
        self.assertEqual(job["match"]["profile_id"], "skilled-profile")

        fetched = self.client.get(
            f"/jobs/{job['id']}", params={"profile_id": "skilled-profile"},
        )
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(fetched.json()["match"], job["match"])

    def test_manual_capture_does_not_score_other_profile(self):
        response = self.client.post(
            "/jobs/manual",
            json=self._payload("req-113-scoped", profile_id="skilled-profile"),
        )
        self.assertEqual(response.status_code, 201, response.text)
        job_id = response.json()["job"]["id"]

        other = self.client.get(
            f"/jobs/{job_id}", params={"profile_id": "other-profile"},
        )
        self.assertEqual(other.status_code, 200, other.text)
        self.assertIsNone(other.json()["match"])
        self.assertEqual(self._match_rows(job_id, "other-profile"), [])

    def test_manual_capture_without_profile_preserves_unscoped_behavior(self):
        response = self.client.post(
            "/jobs/manual",
            json=self._payload("req-113-unscoped"),
        )
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertTrue(body["created"])
        self.assertIsNone(body["job"]["match"])
        job_id = body["job"]["id"]

        fetched = self.client.get(f"/jobs/{job_id}")
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertIsNone(fetched.json()["match"])
        self.assertEqual(self._match_rows(job_id), [])

    def test_manual_capture_with_no_fact_evidence_is_neutral_and_unknown(self):
        response = self.client.post(
            "/jobs/manual",
            json=self._payload(
                "req-113-neutral",
                profile_id="empty-facts-profile",
                description="Experience with Python is helpful in this synthetic role.",
            ),
        )
        self.assertEqual(response.status_code, 201, response.text)
        match = response.json()["job"]["match"]
        self.assertIsNotNone(match)
        self.assertEqual(match["score"], 0)
        requirements = match["components"]["requirements"]
        self.assertTrue(requirements)
        self.assertEqual(requirements[0]["strength"], "UNKNOWN")
        self.assertEqual(requirements[0]["profile_evidence"], "NO_APPROVED_EVIDENCE")

    def test_manual_capture_replay_keeps_one_match_and_conflict_rolls_back(self):
        payload = self._payload("req-113-replay", profile_id="skilled-profile")
        first = self.client.post("/jobs/manual", json=payload)
        self.assertEqual(first.status_code, 201, first.text)
        first_body = first.json()
        job_id = first_body["job"]["id"]

        replay = self.client.post("/jobs/manual", json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        replay_body = replay.json()
        self.assertFalse(replay_body["created"])
        self.assertEqual(replay_body["job"]["match"], first_body["job"]["match"])
        self.assertEqual(len(self._match_rows(job_id, "skilled-profile")), 1)

        conflict = self.client.post(
            "/jobs/manual",
            json=self._payload(
                "req-113-replay",
                profile_id="skilled-profile",
                title="Different Role Title",
            ),
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        rows = self._match_rows(job_id, "skilled-profile")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["score"], first_body["job"]["match"]["score"])


if __name__ == "__main__":
    unittest.main()
