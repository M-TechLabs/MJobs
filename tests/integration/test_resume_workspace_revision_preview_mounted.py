"""The saved-revision preview is mounted on the real app at a non-colliding path (MJ-REF-057)."""
import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.api.main import create_app
from apps.api.resume_workspace_preview import REVISION_PREVIEW_PATH
from packages.persistence.store import Store
from tests.integration.test_resume_workspace_preview_api import ResumeWorkspacePreviewApiTests


class MountedRevisionPreviewTests(ResumeWorkspacePreviewApiTests):
    """Re-run every scoped/stale/foreign-profile/no-write control through create_app."""

    def setUp(self):
        # The real app refuses an unbound workspace, so bind the fixture mode as
        # soon as the inherited setUp migrates its store (before it seeds data).
        original = Store.migrate

        def migrate_and_bind(store):
            original(store)
            store.bind_workspace_mode("FIXTURE")

        patcher = patch.object(Store, "migrate", migrate_and_bind)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        self.output = tempfile.TemporaryDirectory(prefix="mjobs-revision-preview-output-")
        self.addCleanup(self.output.cleanup)
        app = create_app(self.store, "http://127.0.0.1:9", Path(self.output.name),
                         operation_mode="FIXTURE")
        self.client = TestClient(app)
        self.path = f"/profiles/fixture/jobs/{self.job['id']}/resume-workspace/revision-preview"

    def test_foreign_profile_cannot_read_another_profiles_workspace_preview(self):
        # The inherited control posts to the unmounted-collision path; repeat it on the mounted route.
        before = self._state()
        response = self.client.post(
            f"/profiles/other/jobs/{self.job['id']}/resume-workspace/revision-preview",
            json={**self.payload,
                  "expected_profile_version": self.store.profile("other")["version"]},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], {"code": "RESUME_WORKSPACE_STALE_CONTEXT"})
        self.assertNotIn("Python platform support", response.text)
        self.assertEqual(self._state(), before)

    def test_path_constant_is_a_sibling_of_the_editor_draft_preview(self):
        self.assertEqual(REVISION_PREVIEW_PATH,
                         "/profiles/{profile_id}/jobs/{job_id}/resume-workspace/revision-preview")

    def test_editor_draft_preview_route_and_body_are_untouched(self):
        # The saved-revision body is not accepted by the mounted draft preview: it is a different route.
        draft = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/resume-workspace/preview", json=self.payload)
        self.assertEqual(draft.status_code, 422, draft.text)
        revision = self.client.post(self.path, json=self.payload)
        self.assertEqual(revision.status_code, 200, revision.text)
        self.assertIn("preview_text", revision.json())
        draft_ok = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/resume-workspace/preview",
            json={"template_id": self.template["template_id"], "sections": self.sections,
                  "expected_profile_version": self.profile["version"],
                  "expected_job_fingerprint": self.job_fingerprint,
                  "expected_template_version": self.template["version"]})
        self.assertEqual(draft_ok.status_code, 200, draft_ok.text)
        self.assertNotIn("preview_text", draft_ok.json())


if __name__ == "__main__":
    unittest.main()
