"""Synthetic revision-binding regression for the mounted resume editor preview."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.resume_workspace_editor import create_resume_workspace_editor_router
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from packages.persistence import models as m
from packages.persistence.resume_workspace import resume_workspace_revisions
from services.discovery.pipeline import discover
from services.documents.resume_templates import list_resume_templates
from services.documents.tailor import target_fingerprint
from services.documents.resume_workspace import list_resume_workspace_revisions
from services.documents.resume_workspace_preview import build_resume_workspace_draft_preview
from tests.integration.test_spine import PROFILE


class ResumeWorkspaceEditorExpectedVersionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-resume-workspace-version-guard-")
        self.addCleanup(self.temporary.cleanup)
        database = (Path(self.temporary.name) / "workspace.db").as_posix()
        self.store = Store(f"sqlite:///{database}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.facts = [
            {"id": "fact-7", "text": "Maintained approved production systems.",
             "kind": "responsibility", "source": "synthetic profile", "verified": True,
             "user_approved": True, "confidence": 100},
            {"id": "fact-8", "text": "Linux administration.", "kind": "skill",
             "source": "synthetic profile", "verified": True,
             "user_approved": True, "confidence": 100},
        ]
        self.store.save_profile(dict(PROFILE, facts=[dict(row) for row in self.facts]))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        jobs = self.store.jobs("fixture")
        job = jobs[0]
        self.other_job_id = next(row["id"] for row in jobs if row["id"] != job["id"])
        # This is a real, separate local fixture profile, not an auth mock.
        self.store.save_profile(dict(
            PROFILE, id="unselected-profile", name="Unselected Fixture",
            facts=[{**row, "text": f"{row['text']} (unselected profile)"}
                   for row in self.facts],
        ))
        profile = self.store.profile("fixture")
        self.template = next(row for row in list_resume_templates()
                             if row["template_id"] == "verified-headings-v1")
        self.sections = [
            {"section_id": "experience", "visible": True, "position": 0, "fact_ids": ["fact-7"]},
            {"section_id": "skill", "visible": True, "position": 1, "fact_ids": ["fact-8"]},
        ]
        app = FastAPI()
        app.include_router(create_resume_workspace_editor_router(self.store))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.job_id = job["id"]
        self.path = f"/profiles/fixture/jobs/{self.job_id}/resume-workspace"
        self.preview_body = {
            "template_id": self.template["template_id"],
            "sections": self.sections,
            "expected_profile_version": profile["version"],
            "expected_job_fingerprint": target_fingerprint(
                self.store.job(self.job_id, "fixture")),
            "expected_template_version": self.template["version"],
        }

    def _durable_state(self):
        scoped_revisions = list_resume_workspace_revisions(self.store, "fixture", self.job_id)
        with self.store.engine.connect() as connection:
            all_revisions = [dict(row) for row in connection.execute(
                select(resume_workspace_revisions).order_by(resume_workspace_revisions.c.id)
            ).mappings()]
        counts = tuple(self.store.count(name) for name in ("documents", "worker_operations"))
        return scoped_revisions, all_revisions, counts

    def _seed_revision(self, path, preview_body, request_id):
        preview = self.client.post(path + "/preview", json=preview_body)
        self.assertEqual(preview.status_code, 200, preview.text)
        saved = self.client.put(path, json={
            "expected_version": None,
            "profile_version": preview_body["expected_profile_version"],
            "job_fingerprint": preview_body["expected_job_fingerprint"],
            "template_id": preview_body["template_id"],
            "sections": preview_body["sections"],
            "preview_fingerprint": preview.json()["preview_fingerprint"],
            "reviewed": True,
            "request_id": request_id,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["workspace_revision"]["version"], 1)

    def test_optional_expected_version_binds_read_only_preview_and_rejects_stale_scopes(self):
        # Legacy callers may omit the new input and retain the existing response contract.
        legacy = self.client.post(self.path + "/preview", json=self.preview_body)
        self.assertEqual(legacy.status_code, 200, legacy.text)
        legacy_body = legacy.json()
        self.assertIn("rendered_text", legacy_body)
        self.assertIn("template_version", legacy_body)
        self.assertNotIn("base_workspace_version", legacy_body)
        saved = self.client.put(self.path, json={
            "expected_version": None,
            "profile_version": self.preview_body["expected_profile_version"],
            "job_fingerprint": self.preview_body["expected_job_fingerprint"],
            "template_id": self.template["template_id"],
            "sections": self.sections,
            "preview_fingerprint": legacy_body["preview_fingerprint"],
            "reviewed": True,
            "request_id": "expected-version-seed",
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["workspace_revision"]["version"], 1)

        unselected_profile = self.store.profile("unselected-profile")
        unselected_path = f"/profiles/unselected-profile/jobs/{self.job_id}/resume-workspace"
        self._seed_revision(unselected_path, {
            **self.preview_body,
            "expected_profile_version": unselected_profile["version"],
        }, "expected-version-unselected-profile")

        other_job_fingerprint = target_fingerprint(
            self.store.job(self.other_job_id, "fixture"))
        wrong_job_path = f"/profiles/fixture/jobs/{self.other_job_id}/resume-workspace"
        self._seed_revision(wrong_job_path, {
            **self.preview_body,
            "expected_job_fingerprint": other_job_fingerprint,
        }, "expected-version-other-job")

        baseline = self._durable_state()
        guarded_body = {**self.preview_body, "expected_workspace_version": 1}

        # The router fixture has no authenticated-principal layer; this proves
        # a distinct real profile's same-numbered version cannot borrow the
        # selected profile snapshot, not identity-based authorization.
        unselected_profile_preview = self.client.post(
            f"{unselected_path}/preview",
            json=guarded_body,
        )
        self.assertEqual(unselected_profile_preview.status_code, 409, unselected_profile_preview.text)
        self.assertEqual(unselected_profile_preview.json()["detail"]["code"], "RESUME_WORKSPACE_PROFILE_STALE")
        self.assertEqual(self._durable_state(), baseline)

        wrong_job_body = {**guarded_body, "expected_job_fingerprint": self.preview_body["expected_job_fingerprint"]}
        wrong_job = self.client.post(f"{wrong_job_path}/preview", json=wrong_job_body)
        self.assertEqual(wrong_job.status_code, 409, wrong_job.text)
        self.assertEqual(wrong_job.json()["detail"]["code"], "RESUME_WORKSPACE_JOB_STALE")
        self.assertEqual(self._durable_state(), baseline)

        guarded = self.client.post(self.path + "/preview", json=guarded_body)
        self.assertEqual(guarded.status_code, 200, guarded.text)
        self.assertEqual(guarded.json()["base_workspace_version"], 1)
        self.assertEqual(guarded.json()["rendered_text"], legacy_body["rendered_text"])
        self.assertEqual(self._durable_state(), baseline)

        wrong_version = self.client.post(self.path + "/preview", json={
            **self.preview_body, "expected_workspace_version": 2,
        })
        self.assertEqual(wrong_version.status_code, 409, wrong_version.text)
        self.assertEqual(wrong_version.json()["detail"]["code"], "RESUME_WORKSPACE_STALE_VERSION")
        self.assertEqual(self._durable_state(), baseline)

        wrong_snapshot = self.client.post(self.path + "/preview", json={
            **guarded_body, "expected_profile_version": "different-profile-snapshot",
        })
        self.assertEqual(wrong_snapshot.status_code, 409, wrong_snapshot.text)
        self.assertEqual(wrong_snapshot.json()["detail"]["code"], "RESUME_WORKSPACE_PROFILE_STALE")
        self.assertEqual(self._durable_state(), baseline)

        real_list = list_resume_workspace_revisions
        calls = 0

        def moved_after_render(store, profile_id, job_id):
            nonlocal calls
            calls += 1
            revisions = real_list(store, profile_id, job_id)
            if calls == 2:
                return [*revisions[:-1], {**revisions[-1], "version": 2}]
            return revisions

        with patch("apps.api.resume_workspace_editor.list_resume_workspace_revisions",
                   side_effect=moved_after_render):
            moved = self.client.post(self.path + "/preview", json=guarded_body)
        self.assertEqual(calls, 2)
        self.assertEqual(moved.status_code, 409, moved.text)
        self.assertEqual(moved.json()["detail"]["code"], "RESUME_WORKSPACE_STALE_VERSION")
        self.assertEqual(self._durable_state(), baseline)

    def test_guarded_preview_accepts_current_facts_with_an_older_scoped_layout(self):
        self._seed_revision(self.path, self.preview_body, "expected-version-old-layout")
        before = self._durable_state()
        revised_facts = [
            {**row, "text": "Maintained newly approved production systems."}
            if row["id"] == "fact-7" else dict(row)
            for row in self.facts
        ]
        self.store.save_profile(dict(PROFILE, facts=revised_facts))
        current_profile = self.store.profile("fixture")
        self.assertNotEqual(current_profile["version"], self.preview_body["expected_profile_version"])

        refreshed_body = {
            **self.preview_body,
            "expected_profile_version": current_profile["version"],
            "expected_workspace_version": 1,
        }
        response = self.client.post(self.path + "/preview", json=refreshed_body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["base_workspace_version"], 1)
        self.assertIn("Maintained newly approved production systems.", response.json()["rendered_text"])
        self.assertNotIn("Maintained approved production systems.", response.json()["rendered_text"])
        self.assertEqual(self._durable_state(), before)

    def test_guarded_preview_rechecks_profile_and_job_after_render(self):
        self._seed_revision(self.path, self.preview_body, "expected-version-render-race")
        before = self._durable_state()
        real_build = build_resume_workspace_draft_preview

        def mutate_profile_after_render(*args, **kwargs):
            result = real_build(*args, **kwargs)
            previous_profile = self.store.profile("fixture")
            self.store.save_profile(dict(PROFILE, facts=[
                {**row, "text": "Changed during preview rendering."}
                if row["id"] == "fact-7" else dict(row)
                for row in self.facts
            ]))
            current = self.store.profile("fixture")
            self.assertNotEqual(current["version"], previous_profile["version"])
            self.assertEqual(
                next(row["text"] for row in current["facts"] if row["fact_id"] == "fact-7"),
                "Changed during preview rendering.",
            )
            return result

        with patch("apps.api.resume_workspace_editor.build_resume_workspace_draft_preview",
                   side_effect=mutate_profile_after_render):
            profile_race = self.client.post(self.path + "/preview", json={
                **self.preview_body, "expected_workspace_version": 1,
            })
        self.assertEqual(profile_race.status_code, 409, profile_race.text)
        self.assertEqual(profile_race.json()["detail"]["code"], "RESUME_WORKSPACE_PROFILE_STALE")
        self.assertEqual(self._durable_state(), before)

        current_profile = self.store.profile("fixture")
        original_fingerprint = self.preview_body["expected_job_fingerprint"]

        def mutate_job_after_render(*args, **kwargs):
            result = real_build(*args, **kwargs)
            previous_fingerprint = target_fingerprint(self.store.job(self.job_id, "fixture"))
            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == self.job_id)
                                   .values(title="Changed during preview rendering"))
            current_job = self.store.job(self.job_id, "fixture")
            self.assertEqual(current_job["title"], "Changed during preview rendering")
            self.assertNotEqual(target_fingerprint(current_job), previous_fingerprint)
            return result

        with patch("apps.api.resume_workspace_editor.build_resume_workspace_draft_preview",
                   side_effect=mutate_job_after_render):
            job_race = self.client.post(self.path + "/preview", json={
                **self.preview_body,
                "expected_profile_version": current_profile["version"],
                "expected_job_fingerprint": original_fingerprint,
                "expected_workspace_version": 1,
            })
        self.assertEqual(job_race.status_code, 409, job_race.text)
        self.assertEqual(job_race.json()["detail"]["code"], "RESUME_WORKSPACE_JOB_STALE")
        self.assertEqual(self._durable_state(), before)


if __name__ == "__main__":
    unittest.main()
