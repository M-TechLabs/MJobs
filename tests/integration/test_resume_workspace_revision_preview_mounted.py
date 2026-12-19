"""The saved-revision preview is mounted on the real app at a non-colliding path (MJ-REF-057)."""
import json
import shutil
import subprocess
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

    # --- Real API serialization into the companion adapter (JS) ---------------------
    NODE_PROBE = '''
const { adaptResumeDraftReview, buildApprovedFacts, issuedFingerprints } = require(process.argv[2]);
const data = JSON.parse(require('node:fs').readFileSync(process.argv[3], 'utf8'));
(async () => {
  const { current, template, profile, before, after, tamper } = data;
  if (tamper) profile.facts[0].text += ' tampered';
  const approvedFacts = await buildApprovedFacts(profile, issuedFingerprints(after, before));
  const identity = { canonicalJobId: after.job_id, profileId: after.profile_id,
    workspaceVersion: current.version, profileVersion: profile.version,
    jobFingerprint: current.job_fingerprint, templateVersion: template.version,
    captureRequestId: 'capture-1', captureRevision: 1, connectionRevision: 1,
    backendOrigin: 'http://127.0.0.1:8000' };
  const result = adaptResumeDraftReview({ action: 'REVIEW_DRAFT', response: after,
    context: { capture: { status: 'MATCH', canonicalJobId: identity.canonicalJobId,
      requestId: 'capture-1', revision: 1 }, profileId: identity.profileId,
      workspaceVersion: identity.workspaceVersion, profileVersion: identity.profileVersion,
      jobFingerprint: identity.jobFingerprint, templateVersion: identity.templateVersion,
      connectionRevision: 1, backendOrigin: identity.backendOrigin },
    authority: { status: 'CHECKED_LOCAL_API', identity, beforePreview: before, approvedFacts } });
  process.stdout.write(JSON.stringify({ status: result.status, confidence: profile.facts[0].confidence }));
})();
'''

    def _review_in_node(self, tamper=False):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not available")
        job = self.job["id"]
        base = f"/profiles/fixture/jobs/{job}/resume-workspace"
        current = self.client.get(base).json()["current"]
        template = next(row for row in self.client.get("/resume-workspace/templates").json()["templates"]
                        if row["template_id"] == current["template_id"])
        body = {**self.payload, "workspace_version": current["version"],
                "expected_template_version": template["version"]}
        preview = self.client.post(f"{base}/revision-preview", json=body)
        self.assertEqual(preview.status_code, 200, preview.text)
        profile = self.client.get("/profiles/fixture").json()
        payload = {"current": current, "template": template, "profile": profile,
                   "before": preview.json(), "after": preview.json(), "tamper": tamper}
        module = Path(__file__).resolve().parents[2] / "apps" / "browser-companion" / "draft-review.js"
        with tempfile.TemporaryDirectory(prefix="mjobs-review-probe-") as directory:
            data = Path(directory) / "api.json"
            data.write_text(json.dumps(payload), encoding="utf-8")
            done = subprocess.run([node, "-e", self.NODE_PROBE, "-", str(module), str(data)],
                                  capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_sqlalchemy_float_confidence_survives_api_json_into_companion_adapter(self):
        result = self._review_in_node()
        # The persisted Float is serialized by the API as 100.0, which JSON.parse turns into 100.
        self.assertEqual(result["confidence"], 100)
        self.assertEqual(result["status"], "READY_FOR_USER_REVIEW")

    def test_tampered_fact_text_still_fails_closed_in_companion_adapter(self):
        self.assertEqual(self._review_in_node(tamper=True)["status"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()
