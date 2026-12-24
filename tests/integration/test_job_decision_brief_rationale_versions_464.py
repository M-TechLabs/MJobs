"""Persisted match rationale and immutable brief versions for MJ-REF-053 (#464)."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.lifecycle import capture_revision
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from services.matching.job_decision_brief import _digest, _resolve_pointer
from tests.integration.test_spine import PROFILE


class JobDecisionBriefRationaleVersionsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-decision-brief-v-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'brief-versions.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _capture_job(self, request_id="brief-versions"):
        response = self.client.post("/jobs/manual", json={
            "request_id": request_id,
            "title": "Backend Engineer",
            "company": "Synthetic Co",
            "description": (
                "Required skills: Python. Terraform experience is required.\n"
                "Maintain production services."
            ),
            "reference_url": f"https://jobs.example.test/{request_id}",
            "profile_id": "fixture",
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["job"]["id"]

    def _url(self, job_id, suffix=""):
        return f"/profiles/fixture/jobs/{job_id}/decision-brief{suffix}"

    def _append_revision(self, job_id, description):
        with self.store.engine.begin() as connection:
            job = dict(connection.execute(
                select(m.jobs).where(m.jobs.c.id == job_id)
            ).mappings().one())
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == job_id,
            ).values(description=description))
            updated = {**job, "description": description}
            capture_revision(
                connection, updated, recorded_at="2026-12-24T15:00:00Z",
                observed_at="2026-12-24T15:00:00Z",
            )

    def test_persisted_match_rationale_cites_job_and_profile_snapshot_evidence(self):
        job_id = self._capture_job("brief-rationale")
        response = self.client.get(self._url(job_id))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["schema_version"], 3)
        self.assertEqual(
            body["content_sha256"],
            _digest({key: value for key, value in body.items() if key != "content_sha256"}),
        )
        rationale = body["match_rationale"]
        self.assertEqual(rationale["state"], "PARTIAL")
        factors = {factor["skill"]: factor for factor in rationale["factors"]}
        python = factors["Python"]
        self.assertEqual(python["state"], "POSITIVE_MATCH_INFERENCE")
        self.assertEqual(python["attribution"], "INFERENCE_FROM_APPROVED_PROFILE_FACT")
        self.assertEqual(python["profile_fact_refs"], ["career_facts:python"])
        self.assertEqual(python["profile_fact_ref"], "career_facts:python")
        self.assertTrue(python["job_evidence_ref"].startswith("/canonical_job/"))
        self.assertIn(python["job_evidence_ref"], python["inference"])
        self.assertIn("career_facts:python", python["inference"])
        self.assertIn("Python", python["inference"])
        terraform = factors["Terraform"]
        self.assertEqual(terraform["state"], "UNKNOWN")
        self.assertEqual(terraform["reason"], "NO_APPROVED_PROFILE_EVIDENCE")
        self.assertIn("not a qualification judgement", terraform["inference"])
        self.assertNotIn("qualification", terraform["inference"].replace(
            "not a qualification judgement", ""))
        self.assertIn("MATCH_FACTOR_PROFILE_EVIDENCE_MISSING", body["unknowns"])
        self.assertNotIn("MATCH_RATIONALE_STALE_OR_UNBOUND", body["unknowns"])

        with self.store.engine.connect() as connection:
            job = dict(connection.execute(
                select(m.jobs).where(m.jobs.c.id == job_id)
            ).mappings().one())
            snapshot = {
                "canonical_job": job,
                "description_revision": None,
                "posting": None,
                "posting_snapshot": None,
                "posting_candidate": None,
            }
            resolved = _resolve_pointer(snapshot, python["job_evidence_ref"])
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved[0], "Python")

        versions = self.client.get(self._url(job_id, "/versions"))
        self.assertEqual(versions.status_code, 200, versions.text)
        payload = versions.json()
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["versions"][0]["sequence"], 1)
        self.assertEqual(payload["versions"][0]["content_sha256"], body["content_sha256"])

    def test_versions_retained_when_description_and_profile_change(self):
        job_id = self._capture_job("brief-versions")
        first = self.client.get(self._url(job_id))
        self.assertEqual(first.status_code, 200, first.text)
        first_body = first.json()

        self._append_revision(
            job_id,
            "Required skills: Python. Terraform experience is required.\n"
            "Maintain newer production services.",
        )
        recalculate(self.store, "fixture")
        second = self.client.get(self._url(job_id))
        self.assertEqual(second.status_code, 200, second.text)
        second_body = second.json()
        self.assertNotEqual(first_body["scope"]["source_version"],
                            second_body["scope"]["source_version"])
        self.assertNotEqual(first_body["content_sha256"], second_body["content_sha256"])
        self.assertIn("Maintain newer production services.",
                      [row["text"] for row in second_body["responsibilities"]])

        updated_profile = deepcopy(PROFILE)
        updated_profile["facts"] = [
            *updated_profile["facts"],
            {
                "id": "terraform", "text": "Terraform", "kind": "skill",
                "source": "fictional-test-profile", "verified": True,
                "user_approved": True, "confidence": 100,
            },
        ]
        self.store.save_profile(updated_profile)
        recalculate(self.store, "fixture")
        third = self.client.get(self._url(job_id))
        self.assertEqual(third.status_code, 200, third.text)
        third_body = third.json()
        self.assertNotEqual(second_body["scope"]["profile_version"],
                            third_body["scope"]["profile_version"])
        self.assertNotEqual(second_body["content_sha256"], third_body["content_sha256"])
        third_factors = {row["skill"]: row for row in third_body["match_rationale"]["factors"]}
        self.assertEqual(third_factors["Terraform"]["state"], "POSITIVE_MATCH_INFERENCE")

        # A repeated read of the same immutable scope adds no duplicate version.
        repeated = self.client.get(self._url(job_id))
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()["content_sha256"], third_body["content_sha256"])

        history = self.client.get(self._url(job_id, "/versions")).json()
        self.assertEqual(history["count"], 3)
        self.assertEqual([row["sequence"] for row in history["versions"]], [1, 2, 3])
        self.assertEqual(
            [row["content_sha256"] for row in history["versions"]],
            [first_body["content_sha256"], second_body["content_sha256"],
             third_body["content_sha256"]],
        )
        self.assertEqual(
            [row["profile_version"] for row in history["versions"]],
            [first_body["scope"]["profile_version"],
             second_body["scope"]["profile_version"],
             third_body["scope"]["profile_version"]],
        )
        for sequence, expected in ((1, first_body), (2, second_body), (3, third_body)):
            retained = self.client.get(self._url(job_id, f"/versions/{sequence}"))
            self.assertEqual(retained.status_code, 200, retained.text)
            self.assertEqual(retained.json()["brief"], expected)
            self.assertEqual(retained.json()["sequence"], sequence)

        missing = self.client.get(self._url(job_id, "/versions/99"))
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["detail"]["code"],
                         "JOB_DECISION_BRIEF_VERSION_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
