"""Router-level readback, restart, migration and stale-scope proofs for resume impact analysis (#463).

The shared app entrypoint include is deliberately absent here; it waits for the #154 writer.
"""
from pathlib import Path
import tempfile
import unittest

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.resume_impact_analysis import create_resume_impact_analysis_router
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.documents.tailor import target_fingerprint
from tests.integration.test_spine import PROFILE


REPO_ROOT = Path(__file__).resolve().parents[2]


class ResumeImpactAppMountTests(unittest.TestCase):
    JOB_ID = "impact-mount-job"
    FACT_TEXT = "Reduced reopen rate to 4% across 40 sites."
    FACT_SOURCE = "Quarterly service report: 4% reopen rate across 40 sites."

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-resume-impact-mount-")
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'impact-mount.sqlite').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({
            **PROFILE,
            "facts": [{
                "id": "mount-supported", "fact_id": "mount-supported", "kind": "accomplishment",
                "text": self.FACT_TEXT, "source": self.FACT_SOURCE, "verified": True,
                "user_approved": True, "confidence": 95,
            }],
        })
        self._seed_job()
        self.client = self._client()

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _client(self):
        app = FastAPI()
        app.include_router(create_resume_impact_analysis_router(self.store))
        return TestClient(app)

    def _seed_job(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {"id": "impact-mount-company", "name": "Synthetic Systems", "domain": "example.test"})
            upsert(connection, m.jobs, {
                "id": self.JOB_ID, "company_id": "impact-mount-company", "requisition": "impact-mount-job",
                "title": "Systems Engineer", "description": "Synthetic systems role.",
                "skills": ["Linux"], "location": "Remote", "remote_type": "REMOTE", "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "impact-mount-route", "job_id": self.JOB_ID, "company_id": "impact-mount-company",
                "provider": "fixture", "tenant": "impact-mount-test", "requisition": "impact-mount-job",
                "url": "https://jobs.example.test/impact-mount",
            })

    def url(self):
        return f"/profiles/fixture/jobs/{self.JOB_ID}/resume-impact-analyses"

    def scope(self):
        return self.store.profile("fixture"), self.store.job(self.JOB_ID, "fixture")

    def run_payload(self, *, expected_revision=0, request_id="mount-run-1", profile_version=None):
        profile, job = self.scope()
        return {
            "expected_profile_version": profile_version or profile["version"],
            "expected_job_fingerprint": target_fingerprint(job),
            "expected_revision": expected_revision,
            "request_id": request_id,
        }

    def _revision_count(self):
        table = m.metadata.tables["resume_impact_analysis_revisions"]
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(table).where(
                table.c.profile_id == "fixture", table.c.job_id == self.JOB_ID)).scalar_one()

    def test_router_runs_reads_and_decides_without_rewriting_facts(self):
        profile_before = self.scope()[0]["facts"]
        run = self.client.post(self.url(), json=self.run_payload())
        self.assertEqual(run.status_code, 200, run.text)
        body = run.json()
        self.assertTrue(body["readback_verified"])
        self.assertEqual(body["revision"]["revision"], 1)
        finding = next(item for item in body["revision"]["findings"] if item["source_fact_id"] == "mount-supported")

        loaded = self.client.get(self.url())
        self.assertEqual(loaded.status_code, 200, loaded.text)
        self.assertEqual(loaded.json()["current"]["analysis_id"], body["revision"]["analysis_id"])
        self.assertTrue(loaded.json()["current_scope"])

        decision = self.client.post(
            f"{self.url()}/{body['revision']['analysis_id']}/decisions",
            json={
                "finding_id": finding["finding_id"], "decision": "ACKNOWLEDGED", "note": "Reviewed.",
                "expected_profile_version": body["revision"]["profile_version"],
                "expected_job_fingerprint": body["revision"]["job_fingerprint"],
                "expected_revision": 1, "request_id": "mount-decision-1",
            },
        )
        self.assertEqual(decision.status_code, 200, decision.text)
        self.assertTrue(decision.json()["original_fact_preserved"])
        history = self.client.get(self.url()).json()
        self.assertEqual([item["revision"] for item in history["history"]], [2, 1])
        self.assertEqual(history["current"]["decisions"][finding["finding_id"]]["status"], "ACKNOWLEDGED")
        self.assertEqual(self.scope()[0]["facts"], profile_before)

    def test_history_survives_router_and_store_reopen(self):
        run = self.client.post(self.url(), json=self.run_payload())
        self.assertEqual(run.status_code, 200, run.text)
        before = self.client.get(self.url()).json()
        self.client.close()
        self.store.engine.dispose()

        self.store = Store(self.database_url)
        self.store.bind_workspace_mode("FIXTURE")
        self.client = self._client()
        after = self.client.get(self.url())
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(after.json(), before)
        self.assertTrue(after.json()["current_scope"])

    def test_stale_profile_job_or_revision_returns_409_without_history_change(self):
        self.assertEqual(self.client.post(self.url(), json=self.run_payload()).status_code, 200)
        self.assertEqual(self._revision_count(), 1)
        profile, _ = self.scope()

        stale_revision = self.client.post(self.url(), json=self.run_payload(
            expected_revision=0, request_id="mount-stale-revision"))
        self.assertEqual(stale_revision.status_code, 409, stale_revision.text)
        self.assertEqual(stale_revision.json()["detail"]["code"], "RESUME_IMPACT_REVISION_STALE")
        self.assertEqual(self._revision_count(), 1)

        stale_profile = self.client.post(self.url(), json=self.run_payload(
            expected_revision=1, request_id="mount-stale-profile", profile_version="stale-version"))
        self.assertEqual(stale_profile.status_code, 409, stale_profile.text)
        self.assertEqual(stale_profile.json()["detail"]["code"], "RESUME_IMPACT_PROFILE_STALE")

        self.store.save_profile({**profile, "name": "Changed Synthetic Profile"})
        self.assertEqual(self._revision_count(), 1)
        old_analysis = self.client.get(self.url()).json()["current"]
        decision = self.client.post(
            f"{self.url()}/{old_analysis['analysis_id']}/decisions",
            json={
                "finding_id": old_analysis["findings"][0]["finding_id"], "decision": "DISMISSED", "note": None,
                "expected_profile_version": old_analysis["profile_version"],
                "expected_job_fingerprint": old_analysis["job_fingerprint"],
                "expected_revision": 1, "request_id": "mount-stale-decision",
            },
        )
        self.assertEqual(decision.status_code, 409, decision.text)
        self.assertEqual(self._revision_count(), 1)
        self.assertEqual(self.client.get(self.url()).json()["current"]["decisions"],
                         old_analysis["decisions"])

    def test_migration_chain_has_single_head_for_resume_impact_table(self):
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
        scripts = ScriptDirectory.from_config(config)
        self.assertEqual(scripts.get_heads(), ["20261216ri01"])
        revision = scripts.get_revision("20261216ri01")
        self.assertEqual(revision.down_revision, "20261215ai02")
        self.assertIn("resume_impact_analysis_revisions", m.metadata.tables)


if __name__ == "__main__":
    unittest.main()
