"""Synthetic persistence and API regressions for resume impact analysis."""
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, Table, UniqueConstraint

from apps.api.resume_impact_analysis import create_resume_impact_analysis_router
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.documents.tailor import target_fingerprint
from tests.integration.test_spine import PROFILE


TABLE_NAME = "resume_impact_analysis_revisions"
if TABLE_NAME not in m.metadata.tables:
    Table(
        TABLE_NAME,
        m.metadata,
        Column("id", String(128), primary_key=True),
        Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        Column("job_id", ForeignKey("canonical_jobs.id", ondelete="CASCADE"), nullable=False),
        Column("analysis_id", String(128), nullable=False),
        Column("revision", Integer, nullable=False),
        Column("profile_version", String(128), nullable=False),
        Column("job_fingerprint", String(128), nullable=False),
        Column("analyzer_version", Integer, nullable=False),
        Column("findings", JSON, nullable=False),
        Column("decisions", JSON, nullable=False),
        Column("request_id", String(128), nullable=False),
        Column("payload_fingerprint", String(64), nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        UniqueConstraint("profile_id", "job_id", "revision", name="uq_resume_impact_scope_revision"),
        UniqueConstraint("profile_id", "job_id", "request_id", name="uq_resume_impact_scope_request"),
    )


class ResumeImpactAnalysisApiTests(unittest.TestCase):
    JOB_ID = "impact-analysis-job"
    FACT_TEXT = "Reduced reopen rate to 4% across 40 sites."
    FACT_SOURCE = "Quarterly service report: 4% reopen rate across 40 sites."

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-resume-impact-")
        root = Path(self.directory.name)
        self.database_path = root / "impact.sqlite"
        self.store = Store(f"sqlite:///{self.database_path.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({
            **PROFILE,
            "facts": [
                self.fact("impact-supported", self.FACT_TEXT, self.FACT_SOURCE),
                self.fact("impact-unsupported", "Cut incident backlog by 35%.", "Operations notebook, 2022."),
                self.fact("impact-pending", "Reduced errors by 80%.", "Pending review.", user_approved=False),
            ],
        })
        self.store.save_profile({
            **PROFILE, "id": "impact-other-profile", "name": "Other Profile",
            "facts": [self.fact("other-fact", "Built a synthetic system.", "Fixture source.")],
        })
        self._seed_job()
        app = FastAPI()
        app.include_router(create_resume_impact_analysis_router(self.store))
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    @staticmethod
    def fact(fact_id, text, source, *, user_approved=True):
        return {"id": fact_id, "fact_id": fact_id, "kind": "accomplishment", "text": text,
                "source": source, "verified": True, "user_approved": user_approved,
                "confidence": 95}

    def _seed_job(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {"id": "impact-company", "name": "Synthetic Systems", "domain": "example.test"})
            upsert(connection, m.jobs, {
                "id": self.JOB_ID, "company_id": "impact-company", "requisition": "impact-analysis-job",
                "title": "Systems Engineer", "description": "Synthetic systems role.",
                "skills": ["Linux"], "location": "Remote", "remote_type": "REMOTE", "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "impact-route", "job_id": self.JOB_ID, "company_id": "impact-company",
                "provider": "fixture", "tenant": "impact-test", "requisition": "impact-analysis-job",
                "url": "https://jobs.example.test/impact",
            })

    def url(self, profile_id="fixture", job_id=None):
        return f"/profiles/{profile_id}/jobs/{job_id or self.JOB_ID}/resume-impact-analyses"

    def scope(self):
        profile = self.store.profile("fixture")
        job = self.store.job(self.JOB_ID, "fixture")
        return profile, job

    def run_payload(self, *, expected_revision=0, request_id="run-1", profile_version=None,
                    job_fingerprint_value=None):
        profile, job = self.scope()
        return {
            "expected_profile_version": profile_version or profile["version"],
            "expected_job_fingerprint": job_fingerprint_value or target_fingerprint(job),
            "expected_revision": expected_revision,
            "request_id": request_id,
        }

    def _revision_rows(self):
        revision_table = m.metadata.tables[TABLE_NAME]
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                revision_table.select().where(
                    revision_table.c.profile_id == "fixture",
                    revision_table.c.job_id == self.JOB_ID,
                ).order_by(revision_table.c.revision)
            ).mappings()]

    def _assert_changed_scope_requires_fresh_analysis(self, changed_scope):
        first_response = self.client.post(self.url(), json=self.run_payload(request_id="initial-run"))
        self.assertEqual(first_response.status_code, 200, first_response.text)
        first = first_response.json()["revision"]

        if changed_scope == "profile":
            profile, _ = self.scope()
            self.store.save_profile({**profile, "name": "Changed Synthetic Profile"})
        else:
            with self.store.engine.begin() as connection:
                connection.execute(m.jobs.update().where(m.jobs.c.id == self.JOB_ID).values(
                    description="Changed synthetic role."))

        live_profile, live_job = self.scope()
        live_fingerprint = target_fingerprint(live_job)
        if changed_scope == "profile":
            self.assertNotEqual(live_profile["version"], first["profile_version"])
            self.assertEqual(live_fingerprint, first["job_fingerprint"])
        else:
            self.assertEqual(live_profile["version"], first["profile_version"])
            self.assertNotEqual(live_fingerprint, first["job_fingerprint"])

        before_history = self.client.get(self.url())
        self.assertEqual(before_history.status_code, 200, before_history.text)
        before_rows = self._revision_rows()
        before_other_scope = self.client.get(self.url("impact-other-profile"))
        self.assertEqual(before_other_scope.status_code, 200, before_other_scope.text)
        stale = self.client.post(
            f"{self.url()}/{first['analysis_id']}/decisions",
            json={
                "finding_id": first["findings"][0]["finding_id"],
                "decision": "ACKNOWLEDGED",
                "note": "Must not attach a decision to stale evidence.",
                "expected_profile_version": live_profile["version"],
                "expected_job_fingerprint": live_fingerprint,
                "expected_revision": 1,
                "request_id": f"stale-latest-{changed_scope}",
            },
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["detail"]["code"], "RESUME_IMPACT_ANALYSIS_STALE")

        after_history = self.client.get(self.url())
        self.assertEqual(after_history.status_code, 200, after_history.text)
        self.assertEqual(after_history.content, before_history.content)
        self.assertEqual(self._revision_rows(), before_rows)
        after_other_scope = self.client.get(self.url("impact-other-profile"))
        self.assertEqual(after_other_scope.status_code, 200, after_other_scope.text)
        self.assertEqual(after_other_scope.content, before_other_scope.content)
        after_profile, after_job = self.scope()
        self.assertEqual(after_profile, live_profile)
        self.assertEqual(target_fingerprint(after_job), live_fingerprint)

        rerun_response = self.client.post(
            self.url(), json=self.run_payload(expected_revision=1, request_id=f"fresh-run-{changed_scope}"),
        )
        self.assertEqual(rerun_response.status_code, 200, rerun_response.text)
        rerun = rerun_response.json()["revision"]
        self.assertEqual(rerun["revision"], 2)
        finding_id = rerun["findings"][0]["finding_id"]
        fresh_decision = self.client.post(
            f"{self.url()}/{rerun['analysis_id']}/decisions",
            json={
                "finding_id": finding_id,
                "decision": "ACKNOWLEDGED",
                "note": "Reviewed the current synthetic evidence.",
                "expected_profile_version": live_profile["version"],
                "expected_job_fingerprint": live_fingerprint,
                "expected_revision": 2,
                "request_id": f"fresh-decision-{changed_scope}",
            },
        )
        self.assertEqual(fresh_decision.status_code, 200, fresh_decision.text)
        self.assertEqual(fresh_decision.json()["revision"]["revision"], 3)
        self.assertEqual(fresh_decision.json()["revision"]["decisions"][finding_id]["status"], "ACKNOWLEDGED")
        final_history = self.client.get(self.url()).json()["history"]
        self.assertEqual([row["revision"] for row in final_history], [3, 2, 1])
        self.assertEqual(final_history[2], first)
        self.assertEqual(self.client.get(self.url("impact-other-profile")).content, before_other_scope.content)

    def test_fresh_submitted_scope_rejects_analysis_with_old_profile_version_without_mutation(self):
        self._assert_changed_scope_requires_fresh_analysis("profile")

    def test_fresh_submitted_scope_rejects_analysis_with_old_job_fingerprint_without_mutation(self):
        self._assert_changed_scope_requires_fresh_analysis("job")

    def test_analysis_persists_exact_source_metrics_and_decisions_are_append_only(self):
        response = self.client.post(self.url(), json=self.run_payload())
        self.assertEqual(response.status_code, 200, response.text)
        run = response.json()
        self.assertTrue(run["readback_verified"])
        self.assertEqual(run["revision"]["revision"], 1)
        findings = run["revision"]["findings"]
        by_id = {item["source_fact_id"]: item for item in findings}
        self.assertEqual(by_id["impact-supported"]["source_fact_text"], self.FACT_TEXT)
        self.assertEqual([item["evidence_status"] for item in by_id["impact-supported"]["metrics"]], ["SOURCE_MATCH", "SOURCE_MATCH"])
        self.assertEqual([item["evidence_status"] for item in by_id["impact-unsupported"]["metrics"]], ["NEEDS_EVIDENCE"])
        self.assertNotIn("impact-pending", by_id)

        finding_id = by_id["impact-supported"]["finding_id"]
        decision = self.client.post(
            f"{self.url()}/{run['revision']['analysis_id']}/decisions",
            json={
                "finding_id": finding_id, "decision": "ACKNOWLEDGED", "note": "Reviewed synthetic evidence.",
                "expected_profile_version": run["revision"]["profile_version"],
                "expected_job_fingerprint": run["revision"]["job_fingerprint"],
                "expected_revision": 1, "request_id": "decision-1",
            },
        )
        self.assertEqual(decision.status_code, 200, decision.text)
        saved = decision.json()
        self.assertTrue(saved["original_fact_preserved"])
        self.assertEqual(saved["revision"]["revision"], 2)
        self.assertEqual(saved["revision"]["findings"][0]["source_fact_text"], self.FACT_TEXT)
        self.assertEqual(saved["revision"]["decisions"][finding_id]["status"], "ACKNOWLEDGED")

        history = self.client.get(self.url()).json()
        self.assertEqual([item["revision"] for item in history["history"]], [2, 1])
        self.assertEqual(history["current"]["decisions"][finding_id]["status"], "ACKNOWLEDGED")
        replay = self.client.post(
            f"{self.url()}/{run['revision']['analysis_id']}/decisions",
            json={
                "finding_id": finding_id, "decision": "ACKNOWLEDGED", "note": "Reviewed synthetic evidence.",
                "expected_profile_version": run["revision"]["profile_version"],
                "expected_job_fingerprint": run["revision"]["job_fingerprint"],
                "expected_revision": 1, "request_id": "decision-1",
            },
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json()["replayed"])
        conflict = self.client.post(
            f"{self.url()}/{run['revision']['analysis_id']}/decisions",
            json={
                "finding_id": finding_id, "decision": "DISMISSED", "note": None,
                "expected_profile_version": run["revision"]["profile_version"],
                "expected_job_fingerprint": run["revision"]["job_fingerprint"],
                "expected_revision": 1, "request_id": "decision-1",
            },
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["detail"]["code"], "RESUME_IMPACT_REQUEST_CONFLICT")

    def test_stale_expected_revision_is_non_mutating_and_history_survives_store_reopen(self):
        run_response = self.client.post(self.url(), json=self.run_payload(request_id="reopen-run"))
        self.assertEqual(run_response.status_code, 200, run_response.text)
        analysis = run_response.json()["revision"]
        finding_id = analysis["findings"][0]["finding_id"]
        decision_payload = {
            "finding_id": finding_id,
            "decision": "ACKNOWLEDGED",
            "note": "Reviewed synthetic evidence.",
            "expected_profile_version": analysis["profile_version"],
            "expected_job_fingerprint": analysis["job_fingerprint"],
            "expected_revision": 1,
            "request_id": "reopen-decision-accepted",
        }
        accepted = self.client.post(
            f"{self.url()}/{analysis['analysis_id']}/decisions", json=decision_payload,
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        accepted_revision = accepted.json()["revision"]
        self.assertEqual(accepted_revision["revision"], 2)

        before_profile, _ = self.scope()
        before_history = self.client.get(self.url())
        self.assertEqual(before_history.status_code, 200, before_history.text)
        before_history_bytes = before_history.content
        self.assertEqual([item["revision"] for item in before_history.json()["history"]], [2, 1])
        self.assertEqual(before_history.json()["history"][1], analysis)
        revision_table = m.metadata.tables[TABLE_NAME]
        with self.store.engine.connect() as connection:
            before_rows = [dict(row) for row in connection.execute(
                revision_table.select().where(
                    revision_table.c.profile_id == "fixture",
                    revision_table.c.job_id == self.JOB_ID,
                ).order_by(revision_table.c.revision)
            ).mappings()]

        stale_payload = {
            **decision_payload,
            "decision": "DISMISSED",
            "note": None,
            "request_id": "reopen-decision-stale-revision",
        }
        stale = self.client.post(
            f"{self.url()}/{analysis['analysis_id']}/decisions", json=stale_payload,
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["detail"]["code"], "RESUME_IMPACT_REVISION_STALE")

        after_profile, _ = self.scope()
        after_history = self.client.get(self.url())
        self.assertEqual(after_history.status_code, 200, after_history.text)
        self.assertEqual(after_history.content, before_history_bytes)
        self.assertEqual(after_profile, before_profile)
        self.assertEqual(after_profile["version"], before_profile["version"])
        self.assertEqual(after_profile["facts"], before_profile["facts"])
        with self.store.engine.connect() as connection:
            after_rows = [dict(row) for row in connection.execute(
                revision_table.select().where(
                    revision_table.c.profile_id == "fixture",
                    revision_table.c.job_id == self.JOB_ID,
                ).order_by(revision_table.c.revision)
            ).mappings()]
        self.assertEqual(after_rows, before_rows)

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database_path.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        app = FastAPI()
        app.include_router(create_resume_impact_analysis_router(self.store))
        self.client = TestClient(app)
        reopened_history = self.client.get(self.url())
        self.assertEqual(reopened_history.status_code, 200, reopened_history.text)
        self.assertEqual(reopened_history.content, before_history_bytes)
        reopened = reopened_history.json()
        self.assertEqual(reopened["history"][1], analysis)
        self.assertEqual(reopened["history"][0], accepted_revision)
        self.assertEqual(reopened["current"]["decisions"][finding_id]["status"], "ACKNOWLEDGED")
        other_scope = self.client.get(self.url("impact-other-profile"))
        self.assertEqual(other_scope.status_code, 200, other_scope.text)
        self.assertEqual(other_scope.json()["history"], [])
        self.assertIsNone(other_scope.json()["current"])

    def test_rejects_stale_scope_and_conflicting_or_invalid_decisions(self):
        run_response = self.client.post(self.url(), json=self.run_payload())
        self.assertEqual(run_response.status_code, 200, run_response.text)
        revision = run_response.json()["revision"]
        finding_id = revision["findings"][0]["finding_id"]
        base = {
            "finding_id": finding_id, "decision": "ACKNOWLEDGED", "note": None,
            "expected_profile_version": revision["profile_version"],
            "expected_job_fingerprint": revision["job_fingerprint"],
            "expected_revision": 1, "request_id": "decision-stale",
        }
        invalid = self.client.post(f"{self.url()}/{revision['analysis_id']}/decisions", json={**base, "decision": "APPROVED"})
        self.assertEqual(invalid.status_code, 422)
        unknown = self.client.post(f"{self.url()}/{revision['analysis_id']}/decisions", json={**base, "finding_id": "other-finding"})
        self.assertEqual(unknown.status_code, 404)

        profile, _ = self.scope()
        self.store.save_profile({**profile, "name": "Changed Profile"})
        stale_profile = self.client.post(f"{self.url()}/{revision['analysis_id']}/decisions", json=base)
        self.assertEqual(stale_profile.status_code, 409)
        self.assertEqual(stale_profile.json()["detail"]["code"], "RESUME_IMPACT_PROFILE_STALE")

    def test_scope_readback_and_stale_revision_fail_closed(self):
        missing_profile = self.client.get(self.url("missing-profile"))
        self.assertEqual(missing_profile.status_code, 404)
        first = self.client.post(self.url(), json=self.run_payload()).json()["revision"]
        second_run = self.client.post(self.url(), json=self.run_payload(expected_revision=1, request_id="run-2"))
        self.assertEqual(second_run.status_code, 200, second_run.text)
        stale_decision = self.client.post(
            f"{self.url()}/{first['analysis_id']}/decisions",
            json={
                "finding_id": first["findings"][0]["finding_id"], "decision": "DISMISSED", "note": None,
                "expected_profile_version": first["profile_version"],
                "expected_job_fingerprint": first["job_fingerprint"],
                "expected_revision": 1, "request_id": "decision-old-analysis",
            },
        )
        self.assertEqual(stale_decision.status_code, 409)

    def test_job_change_blocks_decisions_and_missing_history_storage_is_sanitized(self):
        run = self.client.post(self.url(), json=self.run_payload()).json()["revision"]
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(m.jobs.c.id == self.JOB_ID).values(description="Changed synthetic role."))
        stale_job = self.client.post(
            f"{self.url()}/{run['analysis_id']}/decisions",
            json={
                "finding_id": run["findings"][0]["finding_id"], "decision": "DISMISSED", "note": None,
                "expected_profile_version": run["profile_version"],
                "expected_job_fingerprint": run["job_fingerprint"],
                "expected_revision": 1, "request_id": "decision-stale-job",
            },
        )
        self.assertEqual(stale_job.status_code, 409)
        self.assertEqual(stale_job.json()["detail"]["code"], "RESUME_IMPACT_JOB_STALE")

        with self.store.engine.begin() as connection:
            connection.exec_driver_sql(f"DROP TABLE {TABLE_NAME}")
        unavailable = self.client.get(self.url())
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(unavailable.json()["detail"]["code"], "RESUME_IMPACT_STORAGE_UNAVAILABLE")
