"""Normal create_app proofs for resume impact analysis (#463).

Covers readback through the shared app entrypoint, SQLite persisted history across
reopen, population with current-scope tracking, injected rollback, stale scope
409s without history change, and the single Alembic head.
"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import services.career_profile.resume_impact_analysis as impact
from apps.api.main import create_app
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
        return TestClient(create_app(self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))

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

    def decision_payload(self, analysis, finding_id, decision, *, expected_revision, request_id):
        return {
            "finding_id": finding_id, "decision": decision, "note": None,
            "expected_profile_version": analysis["profile_version"],
            "expected_job_fingerprint": analysis["job_fingerprint"],
            "expected_revision": expected_revision, "request_id": request_id,
        }

    def _revision_count(self):
        table = m.metadata.tables["resume_impact_analysis_revisions"]
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(table).where(
                table.c.profile_id == "fixture", table.c.job_id == self.JOB_ID)).scalar_one()

    def test_app_runs_reads_and_decides_without_rewriting_facts(self):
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
            json=self.decision_payload(body["revision"], finding["finding_id"], "ACKNOWLEDGED",
                                       expected_revision=1, request_id="mount-decision-1") | {"note": "Reviewed."},
        )
        self.assertEqual(decision.status_code, 200, decision.text)
        self.assertTrue(decision.json()["original_fact_preserved"])
        history = self.client.get(self.url()).json()
        self.assertEqual([item["revision"] for item in history["history"]], [2, 1])
        self.assertEqual(history["current"]["decisions"][finding["finding_id"]]["status"], "ACKNOWLEDGED")
        self.assertEqual(self.scope()[0]["facts"], profile_before)

    def test_population_current_scope_and_injected_rollback(self):
        run = self.client.post(self.url(), json=self.run_payload()).json()["revision"]
        finding_id = run["findings"][0]["finding_id"]
        ack = self.client.post(f"{self.url()}/{run['analysis_id']}/decisions",
                               json=self.decision_payload(run, finding_id, "ACKNOWLEDGED",
                                                          expected_revision=1, request_id="pop-ack"))
        self.assertEqual(ack.status_code, 200, ack.text)
        dismiss = self.client.post(f"{self.url()}/{run['analysis_id']}/decisions",
                                   json=self.decision_payload(run, finding_id, "DISMISSED",
                                                              expected_revision=2, request_id="pop-dismiss"))
        self.assertEqual(dismiss.status_code, 200, dismiss.text)
        history = self.client.get(self.url()).json()
        self.assertEqual([item["revision"] for item in history["history"]], [3, 2, 1])
        self.assertTrue(history["current_scope"])
        self.assertEqual(self._revision_count(), 3)

        original_append = impact._append_revision

        def write_then_fail(*args, **kwargs):
            original_append(*args, **kwargs)
            raise RuntimeError("injected failure after insert")

        with patch.object(impact, "_append_revision", side_effect=write_then_fail):
            rolled_back = self.client.post(f"{self.url()}/{run['analysis_id']}/decisions",
                                           json=self.decision_payload(run, finding_id, "ACKNOWLEDGED",
                                                                      expected_revision=3, request_id="pop-rollback"))
        self.assertEqual(rolled_back.status_code, 503, rolled_back.text)
        self.assertEqual(rolled_back.json()["detail"]["code"], "RESUME_IMPACT_STORAGE_UNAVAILABLE")
        self.assertEqual(self._revision_count(), 3)
        self.assertEqual(self.client.get(self.url()).json(), history)

        profile, _ = self.scope()
        self.store.save_profile({**profile, "name": "Changed Synthetic Profile"})
        stale = self.client.get(self.url()).json()
        self.assertFalse(stale["current_scope"])
        self.assertEqual(len(stale["history"]), 3)

    def test_history_survives_app_and_store_reopen(self):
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
            json=self.decision_payload(old_analysis, old_analysis["findings"][0]["finding_id"], "DISMISSED",
                                       expected_revision=1, request_id="mount-stale-decision"),
        )
        self.assertEqual(decision.status_code, 409, decision.text)
        self.assertEqual(self._revision_count(), 1)
        self.assertEqual(self.client.get(self.url()).json()["current"]["decisions"],
                         old_analysis["decisions"])

    def test_migration_chain_has_single_head_for_resume_impact_table(self):
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
        scripts = ScriptDirectory.from_config(config)
        heads = scripts.get_heads()
        self.assertEqual(len(heads), 1, f"expected one Alembic head, found {heads}")
        feature_revision = scripts.get_revision("20261216ri01")
        self.assertEqual(feature_revision.down_revision, "20261215ai02")
        ancestors = set()
        pending = [heads[0]]
        while pending:
            revision_id = pending.pop()
            if revision_id is None or revision_id in ancestors:
                continue
            ancestors.add(revision_id)
            parents = scripts.get_revision(revision_id).down_revision
            pending.extend((parents,) if isinstance(parents, str) else parents or ())
        self.assertIn("20261216ri01", ancestors, f"resume-impact revision is not an ancestor of {heads[0]}")
        self.assertIn("resume_impact_analysis_revisions", m.metadata.tables)


if __name__ == "__main__":
    unittest.main()
