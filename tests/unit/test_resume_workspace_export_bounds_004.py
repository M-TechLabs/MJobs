"""MJ-REQ-004: reviewed resume workspace rendering has a bounded deadline."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apps.api.resume_workspace_editor import (
    _PUBLIC_ERROR_STATUSES,
    _public_error_code,
)
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents import resume_workspace_export
from services.documents.resume_templates import list_resume_templates
from services.documents.resume_workspace import ResumeWorkspaceError
from services.documents.resume_workspace_export import (
    render_reviewed_resume_workspace_export,
    save_reviewed_resume_workspace_export,
)
from services.documents.resume_workspace_preview import (
    build_resume_workspace_draft_preview,
)
from services.documents.tailor import target_fingerprint
from tests.integration.test_spine import PROFILE


class ResumeWorkspaceExportBoundsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-export-bounds-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.export_root = self.root / "temp-export"
        self.export_root.mkdir()
        self.store = Store(f"sqlite:///{(self.root / 'workspace.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.save_profile(dict(PROFILE, facts=[
            {"id": "fact-python", "text": "Maintained Python service reliability.",
             "kind": "responsibility", "source": "synthetic profile",
             "verified": True, "user_approved": True, "confidence": 100},
        ]))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.job = self.store.jobs("fixture")[0]
        self.profile = self.store.profile("fixture")
        self.job_fingerprint = target_fingerprint(
            self.store.job(self.job["id"], "fixture"))
        self.template = next(
            row for row in list_resume_templates()
            if row["template_id"] == "verified-headings-v1")
        self.sections = [{
            "section_id": "experience", "visible": True, "position": 0,
            "fact_ids": ["fact-python"],
        }]
        preview = build_resume_workspace_draft_preview(
            self.store, "fixture", self.job["id"],
            template_id=self.template["template_id"], sections=self.sections,
            expected_profile_version=self.profile["version"],
            expected_job_fingerprint=self.job_fingerprint,
            expected_template_version=self.template["version"],
        )
        save_reviewed_resume_workspace_export(
            self.store, profile_id="fixture", job_id=self.job["id"],
            expected_version=None, profile_version=self.profile["version"],
            job_fingerprint=self.job_fingerprint,
            template_id=self.template["template_id"], sections=self.sections,
            preview_fingerprint=preview["preview_fingerprint"],
            reviewed=True, request_id="resume-save-1",
        )

    def test_blocked_render_times_out_fail_closed_and_cleans_late_temp(self):
        release = threading.Event()
        entered = threading.Event()
        from services.documents import render as render_module
        original_render_pdf = render_module.render_pdf

        def blocked_render_pdf(path, paragraphs):
            entered.set()
            release.wait(0.8)
            return original_render_pdf(path, paragraphs)

        try:
            with patch.object(tempfile, "tempdir", str(self.export_root)), \
                    patch.object(
                        resume_workspace_export,
                        "EXPORT_FILESYSTEM_TIMEOUT_SECONDS", 0.15,
                    ), \
                    patch.object(render_module, "render_pdf",
                                 side_effect=blocked_render_pdf):
                started = time.monotonic()
                with self.assertRaises(ResumeWorkspaceError) as failure:
                    render_reviewed_resume_workspace_export(
                        self.store, "fixture", self.job["id"], 1, "pdf",
                    )
                elapsed = time.monotonic() - started
            self.assertTrue(entered.is_set())
            self.assertLess(elapsed, 0.6)
            self.assertEqual(
                failure.exception.code, "RESUME_WORKSPACE_EXPORT_TIMEOUT",
            )
            release.set()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and list(self.export_root.iterdir()):
                time.sleep(0.02)
            self.assertEqual(list(self.export_root.iterdir()), [])
        finally:
            release.set()

    def test_txt_export_still_renders_exact_saved_text(self):
        with patch.object(tempfile, "tempdir", str(self.export_root)):
            content = render_reviewed_resume_workspace_export(
                self.store, "fixture", self.job["id"], 1, "txt",
            )
        self.assertIn(b"Maintained Python service reliability.", content)
        self.assertEqual(list(self.export_root.iterdir()), [])
        timeout = ResumeWorkspaceError(
            "RESUME_WORKSPACE_EXPORT_TIMEOUT", "synthetic timeout")
        self.assertEqual(
            _public_error_code(timeout), "RESUME_WORKSPACE_EXPORT_TIMEOUT",
        )
        self.assertEqual(_PUBLIC_ERROR_STATUSES["RESUME_WORKSPACE_EXPORT_TIMEOUT"],
                         504)


if __name__ == "__main__":
    unittest.main()
