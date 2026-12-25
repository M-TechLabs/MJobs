"""Real local API serialization into the companion's tailoring review adapters (MJ-REF-057)."""
import copy
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


MODULE = Path(__file__).resolve().parents[2] / "apps" / "browser-companion" / "draft-review.js"
BACKEND_ORIGIN = "http://127.0.0.1:8000"


class CompanionTailoringRealApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-companion-468-")
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'tailoring.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
        self.job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.profile = self.store.profile("fixture")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root / "documents", operation_mode="FIXTURE"))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temporary.cleanup()

    def _run_node(self, script, payload):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not available")
        with tempfile.TemporaryDirectory(prefix="mjobs-companion-probe-") as directory:
            data = Path(directory) / "api.json"
            data.write_text(json.dumps(payload), encoding="utf-8")
            done = subprocess.run(
                [node, "-e", script, "-", str(MODULE), str(data)],
                capture_output=True, text=True, timeout=60, check=False,
            )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def _job(self):
        response = self.client.get(f"/jobs/{self.job['id']}?profile_id=fixture")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _capture_context(self, job_id):
        return {
            "capture": {
                "status": "MATCH", "canonicalJobId": job_id,
                "requestId": "capture-468", "revision": 1,
            },
            "connectionRevision": 1, "backendOrigin": BACKEND_ORIGIN,
        }

    def test_real_cover_letter_preview_serializes_into_companion_review_adapter(self):
        profile = self.client.get("/profiles/fixture").json()
        job = self._job()
        style, length = "warm", "concise"
        preview = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/cover-letter-preview",
            json={
                "expected_profile_version": profile["version"],
                "expected_job_fingerprint": job["cover_letter_preview_fingerprint"],
                "style": style, "length": length,
            },
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview = preview.json()
        self.assertTrue(preview["source_facts"])
        identity = {
            "canonicalJobId": self.job["id"], "profileId": "fixture",
            "profileVersion": profile["version"],
            "jobFingerprint": job["cover_letter_preview_fingerprint"],
            "style": style, "length": length,
            "captureRequestId": "capture-468", "captureRevision": 1,
            "connectionRevision": 1, "backendOrigin": BACKEND_ORIGIN,
        }
        context = {
            **self._capture_context(self.job["id"]),
            "profileId": "fixture", "profileVersion": profile["version"],
            "jobFingerprint": job["cover_letter_preview_fingerprint"],
            "style": style, "length": length,
        }
        probe = r'''
const { adaptCoverLetterPreview, buildApprovedFacts, coverIssuedFingerprints } = require(process.argv[2]);
const data = JSON.parse(require('node:fs').readFileSync(process.argv[3], 'utf8'));
(async () => {
  const profile = data.tamper
    ? { ...data.profile, facts: data.profile.facts.map((row, i) => i === 0 ? { ...row, text: row.text + ' tampered' } : row) }
    : data.profile;
  const approvedFacts = await buildApprovedFacts(profile, coverIssuedFingerprints(data.preview));
  const reviewed = adaptCoverLetterPreview({
    action: 'REVIEW_COVER_LETTER', response: data.preview, context: data.context,
    authority: { status: 'CHECKED_LOCAL_API', identity: data.identity, approvedFacts },
  });
  console.log(JSON.stringify({
    status: reviewed.status, factCount: (reviewed.factEvidence || []).length,
    beforeText: reviewed.beforeText === undefined ? 'missing' : reviewed.beforeText,
  }));
})();
'''
        payload = {"profile": profile, "preview": preview, "identity": identity, "context": context}
        result = self._run_node(probe, payload)
        self.assertEqual(result["status"], "READY_FOR_USER_REVIEW")
        self.assertEqual(result["factCount"], len(preview["source_facts"]))
        self.assertIsNone(result["beforeText"])
        tampered = self._run_node(probe, {**payload, "tamper": True})
        self.assertEqual(tampered["status"], "BLOCKED")

    def test_real_resume_draft_edit_preview_and_save_serialize_into_companion_adapters(self):
        profile = self.client.get("/profiles/fixture").json()
        job = self._job()
        template = next(
            row for row in self.client.get("/resume-workspace/templates").json()["templates"]
            if row["template_id"] == "verified-headings-v1")
        fact_ids = [row.get("fact_id") or row["id"] for row in profile["facts"]][:2]
        base = f"/profiles/fixture/jobs/{self.job['id']}/resume-workspace"
        sections = [{"section_id": "skill", "visible": True, "position": 0, "fact_ids": fact_ids}]
        payload = {
            "template_id": template["template_id"], "sections": sections,
            "expected_profile_version": profile["version"],
            "expected_job_fingerprint": job["alignment_fingerprint"],
            "expected_template_version": template["version"],
        }
        preview = self.client.post(f"{base}/preview", json=payload)
        self.assertEqual(preview.status_code, 200, preview.text)
        preview = preview.json()
        self.assertEqual(preview["template_version"], template["version"])
        self.assertNotIn("base_workspace_version", preview)

        probe = r'''
const { adaptResumeDraftEdit, validateResumeSaveReceipt, buildApprovedFacts, issuedFingerprints } = require(process.argv[2]);
const data = JSON.parse(require('node:fs').readFileSync(process.argv[3], 'utf8'));
(async () => {
  const profile = data.tamper
    ? { ...data.profile, facts: data.profile.facts.map((row, i) => i === 0 ? { ...row, text: row.text + ' tampered' } : row) }
    : data.profile;
  const response = data.tamper
    ? { ...data.preview, rendered_text: data.preview.rendered_text + '\nTampered' }
    : data.preview;
  const approvedFacts = await buildApprovedFacts(profile, issuedFingerprints(data.preview, data.before || null));
  const reviewed = await adaptResumeDraftEdit({
    action: 'PREVIEW_RESUME_EDIT', response,
    context: { ...data.context, sections: data.preview.sections },
    authority: {
      status: 'CHECKED_LOCAL_API', identity: data.identity,
      beforePreview: data.before, approvedFacts,
    },
  });
  const receipt = data.receipt
    ? validateResumeSaveReceipt({ receipt: data.receipt, expected: data.expected })
    : null;
  console.log(JSON.stringify({
    status: reviewed.status, receipt,
    beforeText: reviewed.beforeText === undefined ? 'missing' : reviewed.beforeText,
    afterText: reviewed.afterText || null,
    previewFingerprint: reviewed.previewFingerprint || null,
  }));
})();
'''
        def identity(workspace_version):
            return {
                "canonicalJobId": self.job["id"], "profileId": "fixture",
                "profileVersion": profile["version"],
                "jobFingerprint": job["alignment_fingerprint"],
                "templateId": template["template_id"], "templateVersion": template["version"],
                "workspaceVersion": workspace_version,
                "captureRequestId": "capture-468", "captureRevision": 1,
                "connectionRevision": 1, "backendOrigin": BACKEND_ORIGIN,
            }

        def context(workspace_version):
            return {
                **self._capture_context(self.job["id"]),
                "profileId": "fixture", "profileVersion": profile["version"],
                "jobFingerprint": job["alignment_fingerprint"],
                "templateId": template["template_id"], "templateVersion": template["version"],
                "workspaceVersion": workspace_version,
            }

        first = self._run_node(probe, {
            "profile": profile, "preview": preview, "before": None,
            "identity": identity(None), "context": context(None),
        })
        self.assertEqual(first["status"], "READY_FOR_REVIEW")
        self.assertIsNone(first["beforeText"])
        self.assertEqual(first["previewFingerprint"], preview["preview_fingerprint"])
        tampered = self._run_node(probe, {
            "profile": profile, "preview": preview, "before": None,
            "identity": identity(None), "context": context(None), "tamper": True,
        })
        self.assertEqual(tampered["status"], "BLOCKED")

        request_id = "companion-first-revision-468"
        saved = self.client.put(base, json={
            "expected_version": None, "profile_version": profile["version"],
            "job_fingerprint": job["alignment_fingerprint"],
            "template_id": template["template_id"], "sections": preview["sections"],
            "preview_fingerprint": preview["preview_fingerprint"],
            "reviewed": True, "request_id": request_id,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        saved = saved.json()
        self.assertEqual(saved["workspace_revision"]["version"], 1)
        history = self.client.get(base)
        self.assertEqual(history.status_code, 200, history.text)
        self.assertIn(saved["workspace_revision"]["id"], [row["id"] for row in history.json()["versions"]])
        checked = self._run_node(probe, {
            "profile": profile, "preview": preview, "before": None,
            "identity": identity(None), "context": context(None),
            "receipt": saved,
            "expected": {
                "profileId": "fixture", "jobId": self.job["id"], "expectedVersion": None,
                "profileVersion": profile["version"],
                "jobFingerprint": job["alignment_fingerprint"],
                "templateId": template["template_id"], "sections": preview["sections"],
                "previewFingerprint": preview["preview_fingerprint"], "requestId": request_id,
            },
        })
        self.assertEqual(checked["status"], "READY_FOR_REVIEW")
        self.assertEqual(checked["receipt"]["version"], 1)
        self.assertFalse(checked["receipt"]["replayed"])

        reordered = [{**sections[0], "fact_ids": list(reversed(fact_ids))}]
        second_payload = {
            **payload, "sections": reordered, "expected_workspace_version": 1,
        }
        before = self.client.post(f"{base}/revision-preview", json={
            "workspace_version": 1, "expected_profile_version": profile["version"],
            "expected_job_fingerprint": job["alignment_fingerprint"],
            "expected_template_version": template["version"],
        })
        self.assertEqual(before.status_code, 200, before.text)
        second_preview = self.client.post(f"{base}/preview", json=second_payload)
        self.assertEqual(second_preview.status_code, 200, second_preview.text)
        second_preview = second_preview.json()
        self.assertEqual(second_preview["base_workspace_version"], 1)
        second = self._run_node(probe, {
            "profile": profile, "preview": second_preview, "before": before.json(),
            "identity": identity(1), "context": context(1),
        })
        self.assertEqual(second["status"], "READY_FOR_REVIEW")
        self.assertEqual(second["beforeText"], before.json()["preview_text"])
        second_save = self.client.put(base, json={
            "expected_version": 1, "profile_version": profile["version"],
            "job_fingerprint": job["alignment_fingerprint"],
            "template_id": template["template_id"], "sections": second_preview["sections"],
            "preview_fingerprint": second_preview["preview_fingerprint"],
            "reviewed": True, "request_id": "companion-second-revision-468",
        })
        self.assertEqual(second_save.status_code, 200, second_save.text)
        self.assertEqual(second_save.json()["workspace_revision"]["version"], 2)


if __name__ == "__main__":
    unittest.main()
