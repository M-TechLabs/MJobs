"""Mounted, read-only Application Kit manifest endpoint for MJ-REF-054 / #465."""
from __future__ import annotations

import hashlib
import json
import unittest
import uuid
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from tests.integration.test_spine import PROFILE

URL = "/profiles/{}/applications/{}/application-kit-manifest"
COLLECTION_URL = "/profiles/{}/applications/{}/application-kit-manifests"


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

    def _document(self, kind, *, fact_ids=("python",), profile_version=None, context=None,
                  document_id=None, version=1, sha256=None):
        with self.store.engine.begin() as c:
            c.execute(m.documents.insert().values(
                id=document_id or (f"doc-{kind}" if version == 1 else f"doc-{kind}-{version}"),
                application_id="app", kind=kind, version=version,
                profile_version=profile_version or self.version, files={},
                fact_ids=list(fact_ids), sha256={} if sha256 is None else sha256,
                template="t",
                created_at="2026-12-18T00:00:00Z", generation_context=context))

    def _get(self, profile="fixture", application="app"):
        return self.client.get(URL.format(profile, application))

    def _post(self, profile="fixture", application="app"):
        return self.client.post(URL.format(profile, application))

    def _kit_rows(self, application="app"):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == application,
                ).order_by(m.application_kit_manifests.c.manifest_version)
            ).mappings()]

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

    def test_prepare_persists_immutable_version_and_identical_retry_reuses_it(self):
        response = self._post()
        self.assertEqual(response.status_code, 200)
        first = response.json()
        self.assertEqual(first["application_id"], "app")
        self.assertEqual(first["manifest_version"], 1)
        self.assertEqual(first["mode"], "PREPARATION_ONLY")
        self.assertIs(first["submission_authorized"], False)
        self.assertIs(first["send_authorized"], False)
        self.assertIs(first["review_required"], True)
        rows = self._kit_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["manifest_version"], 1)
        self.assertEqual(row["manifest_id"], first["manifest_id"])
        self.assertEqual(row["profile_version"], self.version)
        self.assertEqual(row["job_id"], "job")
        self.assertEqual(row["job_fingerprint"], first["job"]["fingerprint"])
        self.assertEqual(row["manifest"], {
            key: value for key, value in first.items()
            if key not in {"application_id", "manifest_version", "created_at"}
        })
        with self.store.engine.connect() as connection:
            application = connection.execute(select(m.applications).where(
                m.applications.c.id == "app")).mappings().one()
            self.assertEqual(application["state"], "PREPARED")
            self.assertEqual(connection.execute(select(m.documents)).all(), [])

        repeated = self._post()
        self.assertEqual(repeated.status_code, 200)
        second = repeated.json()
        self.assertEqual(second["manifest_version"], 1)
        self.assertEqual(second["manifest_id"], first["manifest_id"])
        self.assertEqual(second["created_at"], first["created_at"])
        self.assertEqual(len(self._kit_rows()), 1)
        with self.store.engine.connect() as connection:
            audits = connection.execute(select(m.audit.c.action).where(
                m.audit.c.entity_id == "app",
                m.audit.c.action == "APPLICATION_KIT_PREPARED",
            )).all()
            self.assertEqual(len(audits), 1)

        latest = self.client.get(COLLECTION_URL.format("fixture", "app") + "/latest")
        version = self.client.get(COLLECTION_URL.format("fixture", "app") + "/1")
        self.assertEqual(latest.status_code, 200)
        self.assertEqual(version.status_code, 200)
        self.assertEqual(latest.json(), second)
        self.assertEqual(version.json(), second)
        self.assertEqual(
            self.client.get(COLLECTION_URL.format("fixture", "app") + "/2").status_code,
            404,
        )

    def test_reopened_api_reads_and_replays_the_same_kit_without_submission(self):
        from services.tracking.applications import set_application_pipeline_status

        set_application_pipeline_status(
            self.store, "fixture", "app", "APPLIED", "kit-status-request")
        prepared = self._post()
        self.assertEqual(prepared.status_code, 200)
        manifest = prepared.json()
        self.assertEqual(manifest["manifest_version"], 1)
        self.assertEqual(manifest["mode"], "PREPARATION_ONLY")
        self.assertIs(manifest["submission_authorized"], False)
        self.assertIs(manifest["send_authorized"], False)
        follow_up = manifest["artifacts"]["follow_up"]
        self.assertIn("pending_fact", follow_up["states"])

        # Reopen the persisted workspace with no in-memory state from the POST.
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", Path.cwd(), "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE"))

        collection = COLLECTION_URL.format("fixture", "app")
        for response in (self.client.get(collection + "/latest"),
                         self.client.get(collection + "/1")):
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), manifest)
        download = self.client.get(collection + "/1/follow-up")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(hashlib.sha256(download.content).hexdigest(), follow_up["sha256"]["txt"])
        replay = self._post()
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), manifest)
        self.assertEqual(len(self._kit_rows()), 1)
        with self.store.engine.connect() as connection:
            audit_payload = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == "app",
                m.audit.c.action == "APPLICATION_KIT_PREPARED",
            )).scalar_one()
            self.assertEqual(audit_payload["manifest_id"], manifest["manifest_id"])
            self.assertEqual(audit_payload["manifest_version"], 1)
            self.assertIs(audit_payload["submission_authorized"], False)
            self.assertIs(audit_payload["send_authorized"], False)
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at, m.applications.c.confirmation,
            ).where(m.applications.c.id == "app")).one()
            self.assertEqual(application, ("PREPARED", None, None))
            self.assertEqual(connection.execute(select(m.operations)).all(), [])

    def test_prepare_persists_review_required_missing_unsupported_and_sensitive_states(self):
        self._document("resume", context=None)
        self._answer_export(1, [
            {"question": "Do you have a disability?", "answer_id": None,
             "answer_mode": "USER_ENTERED", "source": "Entered",
             "answer_text": "private synthetic answer"},
        ])
        response = self._post()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["manifest_version"], 1)
        self.assertIs(body["review_required"], True)
        self.assertEqual(body["artifacts"]["cover_letter"]["state"], "missing")
        self.assertEqual(body["artifacts"]["tailored_resume"]["state"], "review_required")
        self.assertIn("unsupported", body["artifacts"]["tailored_resume"]["states"])
        draft = body["artifacts"]["draft_answers"]
        self.assertEqual(draft["state"], "review_required")
        self.assertIn("sensitive_review", draft["states"])
        self.assertTrue(draft["answers"][0]["review_required"])
        self.assertEqual(draft["sensitive_value"], "[REDACTED]")
        stored = self._kit_rows()[0]["manifest"]
        self.assertEqual(stored["artifacts"]["cover_letter"]["state"], "missing")
        self.assertEqual(stored["artifacts"]["tailored_resume"]["states"],
                         body["artifacts"]["tailored_resume"]["states"])
        self.assertNotIn("private synthetic answer", repr(body))
        self.assertNotIn("private synthetic answer", repr(stored))
        self.assertNotIn("Do you have a disability", repr(body))

    def test_new_inputs_append_exact_versions_while_old_versions_stay_immutable(self):
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("resume", fact_ids=("python",),
                       context={"job_fingerprint": fingerprint})
        first = self._post().json()
        self.assertEqual(first["manifest_version"], 1)
        self.assertEqual(first["artifacts"]["tailored_resume"]["state"], "ready")
        self.assertEqual(first["artifacts"]["tailored_resume"]["version"], 1)
        first_row = self._kit_rows()[0]

        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(m.jobs.c.id == "job").values(
                title="Senior Engineer"))
        second = self._post().json()
        self.assertEqual(second["manifest_version"], 2)
        self.assertNotEqual(second["manifest_id"], first["manifest_id"])
        self.assertNotEqual(second["job"]["fingerprint"], first["job"]["fingerprint"])
        self.assertIn("stale", second["artifacts"]["tailored_resume"]["states"])

        self._document("resume",
                       document_id="doc-resume-v2",
                       version=2,
                       fact_ids=("python", "sql"),
                       context={"job_fingerprint": second["job"]["fingerprint"]})
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "app").values(document_version=2))
        third = self._post().json()
        self.assertEqual(third["manifest_version"], 3)
        resume = third["artifacts"]["tailored_resume"]
        self.assertEqual(resume["state"], "ready")
        self.assertEqual(resume["artifact_id"], "doc-resume-v2")
        self.assertEqual(resume["version"], 2)
        self.assertEqual([row["fact_id"] for row in resume["source_facts"]],
                         ["python", "sql"])
        rows = self._kit_rows()
        self.assertEqual([row["manifest_version"] for row in rows], [1, 2, 3])
        self.assertEqual(rows[0], first_row)
        self.assertEqual(
            self.client.get(COLLECTION_URL.format("fixture", "app") + "/1").json(),
            first,
        )
        self.assertEqual(
            self.client.get(COLLECTION_URL.format("fixture", "app") + "/latest").json(),
            third,
        )

    def test_selected_document_revision_mismatch_is_not_bound_to_old_artifacts(self):
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("resume", fact_ids=("python",),
                       context={"job_fingerprint": fingerprint})
        self._document("cover-letter", fact_ids=("python", "sql"),
                       context={"job_fingerprint": fingerprint})
        first = self._post().json()
        self.assertEqual(first["manifest_version"], 1)
        for name, expected_id in (
            ("tailored_resume", "doc-resume"),
            ("cover_letter", "doc-cover-letter"),
        ):
            self.assertEqual(first["artifacts"][name]["artifact_id"], expected_id)
            self.assertEqual(first["artifacts"][name]["version"], 1)
            self.assertEqual(first["artifacts"][name]["state"], "ready")
        first_row = self._kit_rows()[0]

        self._document("resume", document_id="doc-resume-v2", version=2,
                       fact_ids=("python",), context={"job_fingerprint": fingerprint})
        self._document("cover-letter", document_id="doc-cover-letter-v2", version=2,
                       fact_ids=("python", "sql"), context={"job_fingerprint": fingerprint})
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "app").values(document_version=2))
        second = self._post().json()
        self.assertEqual(second["manifest_version"], 2)
        for name, expected_id in (
            ("tailored_resume", "doc-resume-v2"),
            ("cover_letter", "doc-cover-letter-v2"),
        ):
            self.assertEqual(second["artifacts"][name]["artifact_id"], expected_id)
            self.assertEqual(second["artifacts"][name]["version"], 2)
            self.assertEqual(second["artifacts"][name]["state"], "ready")

        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "app").values(document_version=3))
        third = self._post().json()
        self.assertEqual(third["manifest_version"], 3)
        self.assertIs(third["review_required"], True)
        for name in ("tailored_resume", "cover_letter"):
            artifact = third["artifacts"][name]
            self.assertEqual(artifact["state"], "missing")
            self.assertNotIn("artifact_id", artifact)
            self.assertNotIn("version", artifact)
            self.assertNotIn("sha256", artifact)
        rows = sorted(self._kit_rows(), key=lambda row: row["manifest_version"])
        self.assertEqual([row["manifest_version"] for row in rows], [1, 2, 3])
        self.assertEqual(rows[0], first_row)
        self.assertEqual(rows[1]["manifest"], {
            key: value for key, value in second.items()
            if key not in {"application_id", "manifest_version", "created_at"}
        })
        collection = COLLECTION_URL.format("fixture", "app")
        self.assertEqual(self.client.get(collection + "/1").json(), first)
        self.assertEqual(self.client.get(collection + "/2").json(), second)
        self.assertEqual(self.client.get(collection + "/latest").json(), third)

    def test_persisted_manifest_identity_and_artifact_version_mismatch_are_refused(self):
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("resume", fact_ids=("python",),
                       context={"job_fingerprint": fingerprint})
        manifest = self._post().json()
        collection = COLLECTION_URL.format("fixture", "app")
        self.assertEqual(collection, "/profiles/fixture/applications/app/application-kit-manifests")
        self.assertEqual(self.client.get(collection + "/1").json(), manifest)

        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == "app",
            )).mappings().one()
            original = dict(row["manifest"])
            mutated = json.loads(json.dumps(original))
            mutated["artifacts"]["tailored_resume"]["version"] = 2
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row["id"],
            ).values(manifest=mutated))
        for suffix in ("/1", "/latest"):
            response = self.client.get(collection + suffix)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"]["code"],
                             "APPLICATION_KIT_MANIFEST_CHANGED")
        self.assertEqual(self._post().status_code, 409)

        with self.store.engine.begin() as connection:
            rehashed = json.loads(json.dumps(original))
            rehashed["artifacts"]["tailored_resume"]["version"] = 2
            identity = {
                key: rehashed.get(key)
                for key in ("schema", "profile", "job", "artifacts",
                            "context_states", "mode")
            }
            digest = hashlib.sha256(json.dumps(
                identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest()
            rehashed["manifest_id"] = rehashed["identity_sha256"] = digest
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row["id"],
            ).values(manifest=rehashed, manifest_id=digest))
        response = self.client.get(collection + "/1")
        self.assertEqual(response.status_code, 200, response.text)
        partial = response.json()
        self.assertEqual(partial["manifest_id"], digest)
        self.assertEqual(partial["invalid_artifacts"], ["tailored_resume"])
        self.assertEqual(partial["artifacts"]["tailored_resume"],
                         rehashed["artifacts"]["tailored_resume"])
        self.assertEqual(partial["artifacts"]["cover_letter"],
                         rehashed["artifacts"]["cover_letter"])
        regenerated = self._post()
        self.assertEqual(regenerated.status_code, 200, regenerated.text)
        second = regenerated.json()
        self.assertEqual(second["manifest_version"], 2)
        self.assertNotIn("invalid_artifacts", second)
        for name in ("tailored_resume", "cover_letter",
                     "draft_answers", "follow_up"):
            self.assertEqual(second["artifacts"][name],
                             original["artifacts"][name], name)
        self.assertEqual(self.client.get(collection + "/1").json(), partial)

        with self.store.engine.begin() as connection:
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row["id"],
            ).values(
                manifest=original, manifest_id=original["manifest_id"],
            ))
            connection.execute(m.documents.update().where(
                m.documents.c.id == "doc-resume",
            ).values(version=2))
        response = self.client.get(collection + "/1")
        self.assertEqual(response.status_code, 200, response.text)
        partial = response.json()
        self.assertEqual(partial["manifest_id"], original["manifest_id"])
        self.assertEqual(partial["invalid_artifacts"], ["tailored_resume"])
        self.assertEqual(
            self.client.get(collection + "/2").json()["invalid_artifacts"],
            ["tailored_resume"])
        refused = self._post()
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["detail"]["code"],
                         "APPLICATION_KIT_MANIFEST_CHANGED")
        self.assertEqual(self.client.get(collection + "/1").json(), partial)
        self.assertEqual(
            [row["manifest_version"] for row in self._kit_rows()], [1, 2])

    def test_follow_up_download_refuses_mismatched_artifact_version(self):
        from services.applications import kit_manifest as kit_service
        from services.tracking.applications import set_application_pipeline_status

        set_application_pipeline_status(
            self.store, "fixture", "app", "APPLIED", "kit-status")
        manifest = self._post().json()
        self.assertEqual(manifest["artifacts"]["follow_up"]["state"], "review_required")
        collection = COLLECTION_URL.format("fixture", "app")
        exact = self.client.get(collection + "/1/follow-up")
        self.assertEqual(exact.status_code, 200)
        original = kit_service._follow_up_draft

        def mismatched_version(store, profile_id, application, job):
            draft = original(store, profile_id, application, job)
            if draft is None:
                return None
            return (draft[0], draft[1] + 1, draft[2], draft[3])

        with patch("services.applications.kit_manifest._follow_up_draft",
                   side_effect=mismatched_version):
            response = self.client.get(collection + "/1/follow-up")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"],
                         "APPLICATION_KIT_FOLLOW_UP_CHANGED")

    def test_profile_change_records_new_profile_and_lineage_without_rewriting_old_version(self):
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("cover-letter", fact_ids=("python", "sql"),
                       context={"job_fingerprint": fingerprint})
        first = self._post().json()
        self.assertEqual(first["profile"]["version"], self.version)
        old_facts = first["artifacts"]["cover_letter"]["source_facts"]
        self.assertEqual([row["fact_id"] for row in old_facts], ["python", "sql"])
        self.assertTrue(all(len(row["fingerprint"]) == 64 for row in old_facts))
        new_version = self.store.save_profile(dict(PROFILE, name="Alex Updated"))
        self.assertNotEqual(new_version, self.version)
        second = self._post().json()
        self.assertEqual(second["manifest_version"], 2)
        self.assertEqual(second["profile"]["version"], new_version)
        self.assertIn("stale", second["artifacts"]["cover_letter"]["states"])
        rows = self._kit_rows()
        self.assertEqual(rows[0]["profile_version"], self.version)
        self.assertEqual(rows[1]["profile_version"], new_version)
        self.assertEqual(rows[0]["manifest"]["artifacts"]["cover_letter"]["source_facts"],
                         old_facts)
        self.assertEqual(rows[0]["manifest"]["profile"]["version"], self.version)

    def test_concurrent_prepare_requests_serialize_to_one_persisted_version(self):
        from services.applications import kit_manifest as kit_service
        real_build = kit_service.build_application_kit_manifest

        def slow_build(*args, **kwargs):
            time.sleep(0.15)
            return real_build(*args, **kwargs)

        clients = [TestClient(create_app(
            self.store, "http://127.0.0.1:1", Path.cwd(), "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE")) for _ in range(2)]
        barrier = threading.Barrier(2)

        def call(client):
            barrier.wait()
            return client.post(URL.format("fixture", "app"))

        try:
            with patch.object(kit_service, "build_application_kit_manifest",
                              side_effect=slow_build):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    responses = list(pool.map(call, clients))
        finally:
            for client in clients:
                client.close()
        self.assertEqual([response.status_code for response in responses], [200, 200])
        bodies = [response.json() for response in responses]
        self.assertEqual({body["manifest_version"] for body in bodies}, {1})
        self.assertEqual({body["manifest_id"] for body in bodies},
                         {bodies[0]["manifest_id"]})
        self.assertEqual(len(self._kit_rows()), 1)

    def test_failed_prepare_rolls_back_without_duplicate_then_retry_persists_once(self):
        original_audit = self.store._audit
        failed_once = False

        def failing_audit(*args, **kwargs):
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise RuntimeError("synthetic transient persistence failure")
            return original_audit(*args, **kwargs)

        with patch.object(self.store, "_audit", side_effect=failing_audit):
            with self.assertRaisesRegex(RuntimeError, "synthetic transient"):
                self._post()
        self.assertEqual(self._kit_rows(), [])
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit).where(
                m.audit.c.action == "APPLICATION_KIT_PREPARED")).all(), [])

        retried = self._post()
        self.assertEqual(retried.status_code, 200)
        body = retried.json()
        self.assertEqual(body["manifest_version"], 1)
        self.assertEqual(len(self._kit_rows()), 1)
        with self.store.engine.connect() as connection:
            self.assertEqual(len(connection.execute(select(m.audit).where(
                m.audit.c.action == "APPLICATION_KIT_PREPARED")).all()), 1)

    def test_prepare_persists_follow_up_artifact_with_pending_status_fact(self):
        history = [{"type": "status", "status": "APPLIED",
                    "attribution": "USER_REPORTED",
                    "timestamp": "2026-12-01T00:00:00+00:00", "sequence": 3}]
        with self._with_tracking(history):
            body = self._post().json()
        artifact = body["artifacts"]["follow_up"]
        self.assertEqual(artifact["state"], "review_required")
        self.assertIn("pending_fact", artifact["states"])
        self.assertEqual(artifact["version"], 3)
        stored = self._kit_rows()[0]["manifest"]["artifacts"]["follow_up"]
        self.assertEqual(stored["artifact_id"], artifact["artifact_id"])
        self.assertEqual(stored["source_facts"], artifact["source_facts"])
        self.assertNotIn("Following up", repr(body))

    def test_prepare_reads_real_user_reported_follow_up_status(self):
        from services.tracking.applications import set_application_pipeline_status
        set_application_pipeline_status(
            self.store, "fixture", "app", "APPLIED", "kit-status-request")
        response = self._post()
        self.assertEqual(response.status_code, 200)
        artifact = response.json()["artifacts"]["follow_up"]
        self.assertEqual(artifact["state"], "review_required")
        self.assertIn("pending_fact", artifact["states"])
        self.assertEqual(artifact["version"], 1)
        self.assertEqual(len(self._kit_rows()), 1)

    def test_prepare_foreign_profile_or_unknown_application_is_404_and_writes_nothing(self):
        self.assertEqual(self._post(profile="other-profile").status_code, 404)
        self.assertEqual(self._post(application="nope").status_code, 404)
        self.assertEqual(self._kit_rows(), [])
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(
            self.client.get(COLLECTION_URL.format("other-profile", "app") + "/latest").status_code,
            404,
        )

    @staticmethod
    def _signed_manifest(manifest):
        rehashed = json.loads(json.dumps(manifest))
        identity = {
            key: rehashed.get(key)
            for key in ("schema", "profile", "job", "artifacts",
                        "context_states", "mode")
        }
        digest = hashlib.sha256(json.dumps(
            identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        rehashed["manifest_id"] = rehashed["identity_sha256"] = digest
        return rehashed, digest

    def test_legacy_missing_and_present_digest_shapes_read_back(self):
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("resume", context={"job_fingerprint": fingerprint})
        self._answer_export(1, [
            {"question": "Favorite language?", "answer_id": None,
             "answer_mode": "USER_ENTERED", "source": "Entered"},
        ], fingerprint=fingerprint)
        manifest = self._post().json()
        self.assertNotIn("sha256", manifest["artifacts"]["tailored_resume"])
        self.assertEqual(manifest["artifacts"]["draft_answers"]["sha256"],
                         {"txt": "0" * 64})
        self.assertIs(manifest["submission_authorized"], False)
        self.assertIs(manifest["send_authorized"], False)
        collection = COLLECTION_URL.format("fixture", "app")
        self.assertEqual(self.client.get(collection + "/1").json(), manifest)
        self.assertEqual(self.client.get(collection + "/latest").json(), manifest)
        self.assertEqual(self._post().json(), manifest)
        self.assertEqual(len(self._kit_rows()), 1)
        with self.store.engine.connect() as connection:
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
                m.applications.c.confirmation,
            ).where(m.applications.c.id == "app")).one()
            self.assertEqual(application, ("PREPARED", None, None))
            self.assertEqual(connection.execute(select(m.operations)).all(), [])
            self.assertEqual(connection.execute(select(m.attempts)).all(), [])

    def test_corrupt_digest_maps_are_refused_without_normalizing(self):
        good = "a" * 64
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("resume", context={"job_fingerprint": fingerprint},
                       sha256={"txt": good})
        manifest = self._post().json()
        collection = COLLECTION_URL.format("fixture", "app")
        self.assertEqual(self.client.get(collection + "/1").json(), manifest)
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == "app",
            )).mappings().one()
            row_id = row["id"]
            original_manifest = dict(row["manifest"])
        self.assertEqual(original_manifest["artifacts"]["tailored_resume"]["sha256"],
                         {"txt": good})

        def restore():
            with self.store.engine.begin() as connection:
                connection.execute(m.application_kit_manifests.delete().where(
                    m.application_kit_manifests.c.application_id == "app",
                    m.application_kit_manifests.c.manifest_version > 1,
                ))
                connection.execute(m.documents.update().where(
                    m.documents.c.id == "doc-resume").values(sha256={"txt": good}))
                connection.execute(m.application_kit_manifests.update().where(
                    m.application_kit_manifests.c.id == row_id,
                ).values(
                    manifest=original_manifest,
                    manifest_id=original_manifest["manifest_id"],
                ))

        def assert_partial_readback(digest, expected_artifact, *, regenerated):
            for suffix in ("/1", "/latest"):
                response = self.client.get(collection + suffix)
                self.assertEqual(response.status_code, 200, suffix)
                body = response.json()
                self.assertEqual(body["manifest_id"], digest)
                self.assertEqual(body["invalid_artifacts"], ["tailored_resume"])
                self.assertEqual(body["profile"], original_manifest["profile"])
                self.assertEqual(body["job"], original_manifest["job"])
                self.assertEqual(body["artifacts"]["tailored_resume"],
                                 expected_artifact)
            if not regenerated:
                refused = self._post()
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertEqual(refused.json()["detail"]["code"],
                                 "APPLICATION_KIT_MANIFEST_CHANGED")
                self.assertEqual(
                    [row["manifest_version"] for row in self._kit_rows()], [1])
                return
            response = self._post()
            self.assertEqual(response.status_code, 200, response.text)
            repaired = response.json()
            self.assertEqual(repaired["manifest_version"], 2)
            self.assertNotIn("invalid_artifacts", repaired)
            for name in ("tailored_resume", "cover_letter",
                         "draft_answers", "follow_up"):
                self.assertEqual(repaired["artifacts"][name],
                                 original_manifest["artifacts"][name], name)
            old = self.client.get(collection + "/1").json()
            self.assertEqual(old["manifest_id"], digest)
            self.assertEqual(old["invalid_artifacts"], ["tailored_resume"])
            self.assertEqual(old["artifacts"]["tailored_resume"],
                             expected_artifact)
            self.assertEqual(
                [row["manifest_version"] for row in self._kit_rows()], [1, 2])

        with self.store.engine.begin() as connection:
            connection.execute(m.documents.update().where(
                m.documents.c.id == "doc-resume",
            ).values(sha256={"txt": good, "jpeg": "b" * 64}))
        assert_partial_readback(
            original_manifest["manifest_id"],
            original_manifest["artifacts"]["tailored_resume"],
            regenerated=False,
        )
        restore()

        corrupted = json.loads(json.dumps(original_manifest))
        corrupted["artifacts"]["tailored_resume"]["sha256"] = {"txt": "not-a-digest"}
        corrupted, digest = self._signed_manifest(corrupted)
        with self.store.engine.begin() as connection:
            connection.execute(m.documents.update().where(
                m.documents.c.id == "doc-resume",
            ).values(sha256={"txt": "not-a-digest"}))
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row_id,
            ).values(manifest=corrupted, manifest_id=digest))
        assert_partial_readback(
            digest, corrupted["artifacts"]["tailored_resume"], regenerated=False)
        restore()

        corrupted = json.loads(json.dumps(original_manifest))
        corrupted["artifacts"]["tailored_resume"]["sha256"] = {
            "txt": good, "jpeg": "b" * 64,
        }
        corrupted, digest = self._signed_manifest(corrupted)
        with self.store.engine.begin() as connection:
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row_id,
            ).values(manifest=corrupted, manifest_id=digest))
        assert_partial_readback(
            digest, corrupted["artifacts"]["tailored_resume"], regenerated=True)
        restore()

        corrupted = json.loads(json.dumps(original_manifest))
        corrupted["artifacts"]["tailored_resume"]["sha256"] = {"txt": None}
        corrupted, digest = self._signed_manifest(corrupted)
        with self.store.engine.begin() as connection:
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row_id,
            ).values(manifest=corrupted, manifest_id=digest))
        assert_partial_readback(
            digest, corrupted["artifacts"]["tailored_resume"], regenerated=True)
        restore()

        corrupted = json.loads(json.dumps(original_manifest))
        del corrupted["artifacts"]["tailored_resume"]["sha256"]
        corrupted, digest = self._signed_manifest(corrupted)
        with self.store.engine.begin() as connection:
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row_id,
            ).values(manifest=corrupted, manifest_id=digest))
        assert_partial_readback(
            digest, corrupted["artifacts"]["tailored_resume"], regenerated=True)
        restore()
        self.assertEqual(self.client.get(collection + "/1").json(), manifest)

    def test_corrupt_latest_digest_map_is_regenerated_preserving_older_revision(self):
        good = "a" * 64
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("resume", context={"job_fingerprint": fingerprint},
                       sha256={"txt": good})
        first = self._post().json()
        self.assertEqual(first["manifest_version"], 1)
        collection = COLLECTION_URL.format("fixture", "app")
        self.assertEqual(self.client.get(collection + "/1").json(), first)

        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == "job").values(title="Senior Engineer"))
        second = self._post().json()
        self.assertEqual(second["manifest_version"], 2)
        self.assertIn("stale", second["artifacts"]["tailored_resume"]["states"])
        self.assertEqual(second["artifacts"]["tailored_resume"]["sha256"],
                         {"txt": good})
        self.assertEqual(self.client.get(collection + "/1").json(), first)
        self.assertEqual(self.client.get(collection + "/2").json(), second)

        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == "app",
                m.application_kit_manifests.c.manifest_version == 2,
            )).mappings().one()
            row_id = row["id"]
            original_second = dict(row["manifest"])
        corrupted = json.loads(json.dumps(original_second))
        corrupted["artifacts"]["tailored_resume"]["sha256"] = {
            "txt": good, "jpeg": "b" * 64,
        }
        corrupted, digest = self._signed_manifest(corrupted)
        with self.store.engine.begin() as connection:
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row_id,
            ).values(manifest=corrupted, manifest_id=digest))

        self.assertEqual(self.client.get(collection + "/1").json(), first)
        for suffix in ("/2", "/latest"):
            response = self.client.get(collection + suffix)
            self.assertEqual(response.status_code, 200, suffix)
            body = response.json()
            self.assertEqual(body["manifest_id"], digest)
            self.assertEqual(body["invalid_artifacts"], ["tailored_resume"])
            self.assertEqual(body["artifacts"]["tailored_resume"],
                             corrupted["artifacts"]["tailored_resume"])
            self.assertEqual(body["artifacts"]["cover_letter"],
                             second["artifacts"]["cover_letter"])
            self.assertEqual(body["artifacts"]["draft_answers"],
                             second["artifacts"]["draft_answers"])
            self.assertEqual(body["artifacts"]["follow_up"],
                             second["artifacts"]["follow_up"])
        self.assertEqual(self.client.get(collection + "/2").json(), body)
        response = self._post()
        self.assertEqual(response.status_code, 200, response.text)
        third = response.json()
        self.assertEqual(third["manifest_version"], 3)
        self.assertNotIn("invalid_artifacts", third)
        self.assertEqual(third["manifest_id"], second["manifest_id"])
        for name in ("tailored_resume", "cover_letter",
                     "draft_answers", "follow_up"):
            self.assertEqual(third["artifacts"][name],
                             second["artifacts"][name], name)
        self.assertEqual(
            self.client.get(collection + "/2").json()["manifest_id"], digest)
        self.assertEqual(self.client.get(collection + "/latest").json(), third)
        rows = self._kit_rows()
        self.assertEqual([row["manifest_version"] for row in rows], [1, 2, 3])
        self.assertEqual(rows[0]["manifest"], {
            key: value for key, value in first.items()
            if key not in {"application_id", "manifest_version", "created_at"}
        })
        self.assertEqual(rows[1]["manifest_id"], digest)
        self.assertEqual(rows[1]["manifest"]["artifacts"]["tailored_resume"],
                         corrupted["artifacts"]["tailored_resume"])
        self.assertEqual(rows[2]["manifest_id"], second["manifest_id"])
        self.assertEqual(rows[2]["manifest"], {
            key: value for key, value in third.items()
            if key not in {"application_id", "manifest_version", "created_at"}
        })
        self.assertIs(first["submission_authorized"], False)
        self.assertIs(first["send_authorized"], False)
        with self.store.engine.connect() as connection:
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
                m.applications.c.confirmation,
            ).where(m.applications.c.id == "app")).one()
            self.assertEqual(application, ("PREPARED", None, None))
            self.assertEqual(connection.execute(select(m.operations)).all(), [])
            self.assertEqual(connection.execute(select(m.attempts)).all(), [])

    def test_corrupt_follow_up_digest_map_refuses_old_download_and_regenerates_valid_version(self):
        from services.tracking.applications import set_application_pipeline_status

        set_application_pipeline_status(
            self.store, "fixture", "app", "APPLIED", "kit-status")
        manifest = self._post().json()
        follow_up = manifest["artifacts"]["follow_up"]
        self.assertEqual(set(follow_up["sha256"]), {"txt"})
        collection = COLLECTION_URL.format("fixture", "app")
        initial_download = self.client.get(collection + "/1/follow-up")
        self.assertEqual(initial_download.status_code, 200)
        valid_bytes = initial_download.content
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == "app",
            )).mappings().one()
            row_id = row["id"]
            original = dict(row["manifest"])
        corrupted = json.loads(json.dumps(original))
        corrupted["artifacts"]["follow_up"]["sha256"] = {
            "txt": follow_up["sha256"]["txt"], "jpeg": "b" * 64,
        }
        corrupted, digest = self._signed_manifest(corrupted)
        with self.store.engine.begin() as connection:
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row_id,
            ).values(manifest=corrupted, manifest_id=digest))
        for suffix in ("/1", "/latest"):
            response = self.client.get(collection + suffix)
            self.assertEqual(response.status_code, 200, suffix)
            body = response.json()
            self.assertEqual(body["manifest_id"], digest)
            self.assertEqual(body["invalid_artifacts"], ["follow_up"])
            self.assertEqual(body["artifacts"]["follow_up"],
                             corrupted["artifacts"]["follow_up"])
            self.assertEqual(body["artifacts"]["tailored_resume"],
                             manifest["artifacts"]["tailored_resume"])
            self.assertEqual(body["artifacts"]["cover_letter"],
                             manifest["artifacts"]["cover_letter"])
            self.assertEqual(body["artifacts"]["draft_answers"],
                             manifest["artifacts"]["draft_answers"])
        follow_up_response = self.client.get(collection + "/1/follow-up")
        self.assertEqual(follow_up_response.status_code, 409)
        self.assertEqual(follow_up_response.json()["detail"]["code"],
                         "APPLICATION_KIT_MANIFEST_CHANGED")
        response = self._post()
        self.assertEqual(response.status_code, 200, response.text)
        repaired = response.json()
        self.assertEqual(repaired["manifest_version"], 2)
        self.assertNotIn("invalid_artifacts", repaired)
        for name in ("tailored_resume", "cover_letter",
                     "draft_answers", "follow_up"):
            self.assertEqual(repaired["artifacts"][name],
                             manifest["artifacts"][name], name)
        self.assertEqual(repaired["profile"], manifest["profile"])
        self.assertEqual(repaired["job"], manifest["job"])
        old = self.client.get(collection + "/1").json()
        self.assertEqual(old["manifest_id"], digest)
        self.assertEqual(old["invalid_artifacts"], ["follow_up"])
        self.assertEqual(old["artifacts"]["follow_up"],
                         corrupted["artifacts"]["follow_up"])
        regenerated_download = self.client.get(collection + "/2/follow-up")
        self.assertEqual(regenerated_download.status_code, 200,
                         regenerated_download.text)
        self.assertEqual(regenerated_download.content, valid_bytes)
        rows = self._kit_rows()
        self.assertEqual([row["manifest_version"] for row in rows], [1, 2])
        self.assertEqual(rows[0]["manifest_id"], digest)
        self.assertEqual(rows[1]["manifest_id"], manifest["manifest_id"])
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == "job").values(title="Senior Engineer Updated"))
        old_changed = self.client.get(collection + "/1/follow-up")
        self.assertEqual(old_changed.status_code, 409)
        self.assertEqual(old_changed.json()["detail"]["code"],
                         "APPLICATION_KIT_MANIFEST_CHANGED")
        new_changed = self.client.get(collection + "/2/follow-up")
        self.assertEqual(new_changed.status_code, 409)
        self.assertEqual(new_changed.json()["detail"]["code"],
                         "APPLICATION_KIT_FOLLOW_UP_CHANGED")

    def test_partial_repair_of_multiple_invalid_artifacts_preserves_valid_items_and_history(self):
        from services.tracking.applications import set_application_pipeline_status

        set_application_pipeline_status(
            self.store, "fixture", "app", "APPLIED", "partial-repair-status")
        fingerprint = self._get().json()["job"]["fingerprint"]
        self._document("resume", context={"job_fingerprint": fingerprint},
                       sha256={"txt": "a" * 64})
        self._document("cover-letter", context={"job_fingerprint": fingerprint},
                       sha256={"txt": "b" * 64})
        self._answer_export(1, [
            {"question": "Favorite language?", "answer_id": None,
             "answer_mode": "USER_ENTERED", "source": "Entered"},
        ], fingerprint=fingerprint)
        first = self._post().json()
        self.assertEqual(first["manifest_version"], 1)
        collection = COLLECTION_URL.format("fixture", "app")
        follow_up_bytes = self.client.get(collection + "/1/follow-up").content
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == "app",
            )).mappings().one()
            row_id = row["id"]
            corrupted = json.loads(json.dumps(row["manifest"]))
            draft = corrupted["artifacts"]["draft_answers"]
            draft["states"] = ["generation_failed", "unsupported"]
            draft["generation_error"] = "ANSWER_EXPORT_FAILED"
            draft["review_required"] = True
            corrupted, digest = self._signed_manifest(corrupted)
            connection.execute(m.documents.update().where(
                m.documents.c.id == "doc-resume",
            ).values(sha256={"txt": "not-a-digest"}))
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row_id,
            ).values(manifest=corrupted, manifest_id=digest))
        partial = self.client.get(collection + "/latest")
        self.assertEqual(partial.status_code, 200, partial.text)
        partial_body = partial.json()
        self.assertEqual(partial_body["manifest_id"], digest)
        self.assertEqual(partial_body["invalid_artifacts"],
                         ["tailored_resume", "draft_answers"])
        self.assertEqual(partial_body["artifacts"]["cover_letter"],
                         first["artifacts"]["cover_letter"])
        self.assertEqual(partial_body["artifacts"]["follow_up"],
                         first["artifacts"]["follow_up"])
        self.assertEqual(partial_body["artifacts"]["draft_answers"],
                         corrupted["artifacts"]["draft_answers"])
        self.assertEqual(self.client.get(collection + "/1").json(), partial_body)

        repaired_response = self._post()
        self.assertEqual(repaired_response.status_code, 200,
                         repaired_response.text)
        second = repaired_response.json()
        self.assertEqual(second["manifest_version"], 2)
        self.assertNotIn("invalid_artifacts", second)
        self.assertEqual(second["profile"], first["profile"])
        self.assertEqual(second["job"], first["job"])
        resume = second["artifacts"]["tailored_resume"]
        self.assertEqual(resume["state"], "missing")
        self.assertTrue(resume["review_required"])
        self.assertEqual(resume["states"], ["generation_failed"])
        self.assertEqual(resume["generation_error"], "DOCUMENT_DIGEST_INVALID")
        self.assertFalse(any(key in resume for key in (
            "artifact_id", "version", "sha256")))
        for name in ("cover_letter", "draft_answers", "follow_up"):
            self.assertEqual(second["artifacts"][name],
                             first["artifacts"][name], name)
        self.assertEqual(self.client.get(collection + "/latest").json(), second)
        self.assertEqual(self.client.get(collection + "/1").json(), partial_body)
        self.assertEqual(self.client.get(collection + "/1/follow-up").content,
                         follow_up_bytes)
        self.assertEqual(self.client.get(collection + "/2/follow-up").content,
                         follow_up_bytes)
        rows = self._kit_rows()
        self.assertEqual([row["manifest_version"] for row in rows], [1, 2])
        self.assertEqual(rows[0]["manifest_id"], digest)
        self.assertEqual(rows[1]["manifest_id"], second["manifest_id"])
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == "job",
            ).values(title="Senior Engineer After Partial Repair"))
        for version in (1, 2):
            changed = self.client.get(f"{collection}/{version}/follow-up")
            self.assertEqual(changed.status_code, 409)
            self.assertEqual(changed.json()["detail"]["code"],
                             "APPLICATION_KIT_FOLLOW_UP_CHANGED")
        with self.store.engine.connect() as connection:
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.applications.c.id == "app")).one()
            self.assertEqual(tuple(application), ("PREPARED", None))
            self.assertEqual(connection.execute(select(m.operations)).all(), [])


if __name__ == "__main__":
    unittest.main()
