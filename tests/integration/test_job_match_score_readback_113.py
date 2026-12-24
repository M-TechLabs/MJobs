"""The stated 91/100 example and incomplete inputs, scored and read back (#113 / MJ-REQ-112).

Runs the production scorer (``recalculate``), persists to the match table the
Jobs screen reads, and reads both the list and detail API responses.
"""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.matching import recalculate
from services.matching.engine import format_match_score
from tests.integration.test_spine import PROFILE


PROFILE_ID = "score-readback-profile"
REQUIRED_SKILLS = [f"Synthetic Skill {index:03d}" for index in range(100)]


class JobMatchScoreReadbackTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-score-readback-113-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'jobs.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(
            PROFILE,
            id=PROFILE_ID,
            email="readback@example.test",
            facts=[{
                "id": f"readback-fact-{index:03d}",
                "kind": "skill",
                "text": skill,
                "source": "Synthetic resume entry",
                "verified": True,
                "user_approved": True,
                "confidence": 95,
            } for index, skill in enumerate(REQUIRED_SKILLS[:91])],
        ))
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="readback-company", name="Synthetic Employer", domain="example.test"))
            for job_id, skills in (("job-ninety-one", REQUIRED_SKILLS), ("job-incomplete", [])):
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id="readback-company", requisition=job_id,
                    title="Synthetic Role", description="Synthetic readback fixture",
                    location="Remote", remote_type="REMOTE", skills=skills,
                    attributes={"skill_evidence": "structured_required_skills"},
                ))
                connection.execute(m.routes.insert().values(
                    id=job_id, job_id=job_id, company_id="readback-company",
                    provider="manual", tenant="user-entry", requisition=job_id,
                    url=f"https://jobs.example.test/{job_id}",
                ))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _read(self):
        listed = self.client.get("/jobs", params={"profile_id": PROFILE_ID})
        self.assertEqual(listed.status_code, 200, listed.text)
        self.listed_order = [row["id"] for row in listed.json()["jobs"]]
        rows = {row["id"]: row for row in listed.json()["jobs"]}
        details = {}
        for job_id in ("job-ninety-one", "job-incomplete"):
            response = self.client.get(f"/jobs/{job_id}", params={"profile_id": PROFILE_ID})
            self.assertEqual(response.status_code, 200, response.text)
            details[job_id] = response.json()["match"]
        return rows, details

    def test_every_listed_job_reads_back_a_score_or_an_explicit_unknown(self):
        rows, details = self._read()
        self.assertEqual(set(rows), {"job-ninety-one", "job-incomplete"})
        self.assertTrue(all(row["match_score"] is None for row in rows.values()))
        self.assertTrue(all(match is None for match in details.values()))

        recalculate(self.store, PROFILE_ID)
        rows, details = self._read()

        # "job-incomplete" sorts first by id, so only score ordering puts it last.
        self.assertEqual(self.listed_order, ["job-ninety-one", "job-incomplete"])
        self.assertEqual(rows["job-ninety-one"]["match_score"], 91)
        match = details["job-ninety-one"]
        self.assertEqual(format_match_score(match["score"]), "91/100 — Excellent Match")
        self.assertEqual(len(match["components"]["matched"]), 91)
        self.assertEqual(len(match["missing"]), 9)

        self.assertIsNone(rows["job-incomplete"]["match_score"])
        incomplete = details["job-incomplete"]
        self.assertIsNone(incomplete["score"])
        self.assertIsNone(incomplete["components"]["skill_evidence_coverage"]["percentage"])
        self.assertEqual(incomplete["components"]["detected"], [])


if __name__ == "__main__":
    unittest.main()
