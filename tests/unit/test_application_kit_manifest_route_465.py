"""Mounted, read-only Application Kit manifest endpoint for MJ-REF-054 / #465."""
from __future__ import annotations

import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from tests.integration.test_spine import PROFILE

URL = "/profiles/{}/applications/{}/application-kit-manifest"


class ApplicationKitManifestRouteTests(unittest.TestCase):
    def setUp(self):
        self.database = Path.cwd() / f".mjobs-kit-manifest-{uuid.uuid4().hex}.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile(dict(PROFILE, id="other-profile", name="Other",
                                     email="other@example.invalid"))
        self.version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as c:
            upsert(c, m.companies, {"id": "co", "name": "Synthetic Co", "domain": "example.invalid"})
            upsert(c, m.jobs, {"id": "job", "company_id": "co", "requisition": "r",
                               "title": "Engineer", "description": "Synthetic role",
                               "skills": [], "location": "Remote", "remote_type": "REMOTE"})
            upsert(c, m.routes, {"id": "route", "job_id": "job", "company_id": "co",
                                 "provider": "workday", "tenant": "t", "requisition": "r",
                                 "url": "https://jobs.example.invalid/r"})
            c.execute(m.applications.insert().values(
                id="app", job_id="job", route_id="route", profile_id="fixture",
                profile_version=self.version, state="PREPARED", target="REAL",
                fact_ids=[], trace=[], created_at="2026-12-18T00:00:00Z"))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", Path.cwd(), "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE"))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.database.unlink(missing_ok=True)

    def _document(self, kind, *, fact_ids=("python",), profile_version=None, context=None):
        with self.store.engine.begin() as c:
            c.execute(m.documents.insert().values(
                id=f"doc-{kind}", application_id="app", kind=kind, version=1,
                profile_version=profile_version or self.version, files={},
                fact_ids=list(fact_ids), sha256={}, template="t",
                created_at="2026-12-18T00:00:00Z", generation_context=context))

    def _get(self, profile="fixture", application="app"):
        return self.client.get(URL.format(profile, application))

    def test_no_documents_reports_required_artifacts_missing_and_never_authorizes(self):
        response = self._get()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["review_required"])
        for name in ("tailored_resume", "cover_letter", "draft_answers"):
            self.assertEqual(body["artifacts"][name]["state"], "missing")
        self.assertIs(body["submission_authorized"], False)
        self.assertIs(body["send_authorized"], False)
        self.assertEqual(body["mode"], "PREPARATION_ONLY")

    def test_saved_documents_without_recorded_job_fingerprint_are_unsupported(self):
        self._document("resume")
        artifact = self._get().json()["artifacts"]["tailored_resume"]
        self.assertEqual(artifact["state"], "review_required")
        self.assertIn("unsupported", artifact["states"])

    def test_bound_document_with_verified_facts_is_ready_and_read_only(self):
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("cover-letter", fact_ids=("python", "sql"),
                       context={"job_fingerprint": fingerprint})
        before = self._get().json()
        artifact = before["artifacts"]["cover_letter"]
        self.assertEqual(artifact["state"], "ready")
        self.assertEqual([f["fact_id"] for f in artifact["source_facts"]], ["python", "sql"])
        # Idempotent: identical inputs give an identical manifest id; no row written.
        self.assertEqual(self._get().json()["manifest_id"], before["manifest_id"])
        with self.store.engine.connect() as c:
            self.assertEqual(c.execute(m.documents.select()).fetchall().__len__(), 1)

    def test_stale_profile_version_and_pending_or_absent_facts_require_review(self):
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("resume", fact_ids=("python", "ghost"),
                       profile_version="0" * 64, context={"job_fingerprint": fingerprint})
        states = self._get().json()["artifacts"]["tailored_resume"]["states"]
        self.assertIn("stale", states)
        self.assertIn("missing_source", states)

    def test_unapproved_fact_is_pending_and_review_required(self):
        self.store.save_profile(dict(PROFILE, facts=[
            dict(PROFILE["facts"][0], user_approved=False), PROFILE["facts"][1]]))
        profile_version = self.store.profile("fixture")["version"]
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("resume", profile_version=profile_version,
                       context={"job_fingerprint": fingerprint})
        artifact = self._get().json()["artifacts"]["tailored_resume"]
        self.assertIn("pending_fact", artifact["states"])
        self.assertTrue(artifact["review_required"])

    def _answer_export(self, version, items, *, fingerprint=None):
        context = {"mode": "REVIEWED_APPLICATION_ANSWERS", "items": items}
        if fingerprint is not None:
            context["job_fingerprint"] = fingerprint
        with self.store.engine.begin() as c:
            c.execute(m.documents.insert().values(
                id=f"export-{version}", application_id="app",
                kind="application-answer-export", version=version,
                profile_version=self.version, files={"txt": "answers/x.txt"},
                fact_ids=[], sha256={"txt": "0" * 64},
                template="reviewed-application-answers-v1",
                created_at="2026-12-18T00:00:00Z", generation_context=context))

    def test_missing_answer_export_stays_missing(self):
        artifact = self._get().json()["artifacts"]["draft_answers"]
        self.assertEqual(artifact["state"], "missing")

    def test_reviewed_answer_export_reports_real_status_without_answer_text(self):
        self._answer_export(1, [
            {"question": "Favorite language?", "answer_id": None,
             "answer_mode": "USER_ENTERED", "source": "Entered"},
            {"question": "Do you have a disability?", "answer_id": None,
             "answer_mode": "USER_ENTERED", "source": "Entered"},
        ])
        self._answer_export(2, [
            {"question": "Favorite language?", "answer_id": None,
             "answer_mode": "USER_ENTERED", "source": "Entered"},
        ])
        body = self._get().json()
        artifact = body["artifacts"]["draft_answers"]
        # Latest export (version 2) is the one bound; the artifact is not missing.
        self.assertNotEqual(artifact["state"], "missing")
        self.assertEqual(artifact["version"], 2)
        self.assertEqual(len(artifact["answers"]), 1)
        self.assertTrue(artifact["review_required"])
        # The job snapshot and fact fingerprints are not recorded, so the
        # artifact must not be reported as ready.
        self.assertIn("unsupported", artifact["states"])
        self.assertNotEqual(artifact["state"], "ready")
        self.assertIs(body["submission_authorized"], False)
        self.assertNotIn("Favorite language", str(body))

    def test_sensitive_entered_answer_is_flagged_for_review(self):
        self._answer_export(1, [
            {"question": "Do you have a disability?", "answer_id": None,
             "answer_mode": "USER_ENTERED", "source": "Entered"},
        ])
        artifact = self._get().json()["artifacts"]["draft_answers"]
        self.assertTrue(artifact["answers"][0]["review_required"])
        self.assertIn("sensitive_review", artifact["states"])

    def _with_tracking(self, history):
        return patch(
            "services.tracking.follow_up_drafts.list_application_tracking",
            side_effect=lambda store, profile, ids: {app_id: {"history": history} for app_id in ids})

    def test_follow_up_is_missing_without_a_user_reported_applied_status(self):
        with self._with_tracking([]):
            artifact = self._get().json()["artifacts"]["follow_up"]
        self.assertEqual(artifact["state"], "missing")

    def test_user_reported_applied_status_binds_content_addressed_follow_up(self):
        history = [{"type": "status", "status": "APPLIED", "attribution": "USER_REPORTED",
                    "timestamp": "2026-12-01T00:00:00+00:00", "sequence": 3}]
        with self._with_tracking(history):
            first = self._get().json()
            second = self._get().json()
        artifact = first["artifacts"]["follow_up"]
        self.assertEqual(len(artifact["artifact_id"]), 64)
        self.assertEqual(artifact["version"], 3)
        # Drafts are never verified, so the artifact always needs review.
        self.assertEqual(artifact["state"], "review_required")
        self.assertIn("pending_fact", artifact["states"])
        self.assertIs(first["submission_authorized"], False)
        self.assertIs(first["send_authorized"], False)
        # Identity is deterministic across reads and excludes the body text.
        self.assertEqual(second["artifacts"]["follow_up"]["artifact_id"], artifact["artifact_id"])
        self.assertEqual(second["manifest_id"], first["manifest_id"])
        self.assertNotIn("Following up", str(first))

    def test_foreign_profile_or_unknown_application_is_404(self):
        self.assertEqual(self._get(profile="other-profile").status_code, 404)
        self.assertEqual(self._get(application="nope").status_code, 404)


if __name__ == "__main__":
    unittest.main()
