"""Offline Chromium collection of an image-backed job next to a structured one."""
import base64
import unittest
from unittest.mock import patch

from fixtures.form_scans import custom_rendered_form
from services.applications import form_ocr
from services.discovery.sources.accessibility_dom import AccessibilityDomCollection
from tests.integration.test_accessibility_dom_strategy_018 import ORIGIN, _page_budget_check


class SourceImageOcrTests(unittest.TestCase):
    def _collect(self, attributes):
        png = custom_rendered_form(labels=("Build reliable systems",), width=720, height=180)
        image = base64.b64encode(png).decode("ascii")
        html = (
            "<article><h2>First job</h2><dl><dt>Employer</dt><dd>Example Co</dd>"
            "<dt>Description</dt><dd>"
            f'<img {attributes} src="data:image/png;base64,{image}">'
            "</dd></dl><a href='/jobs/first'>Apply</a></article>"
            "<article><h2>Other job</h2><dl><dt>Employer</dt><dd>Example Co</dd>"
            "<dt>Description</dt><dd>Other description</dd></dl>"
            "<a href='/jobs/other'>Apply</a></article>"
        )
        source = AccessibilityDomCollection("fixture", check=_page_budget_check(), trusted_origin=ORIGIN)
        with patch.object(source, "_fetch_document", return_value=(html.encode(), "text/html")) as fetch:
            batch = source.search()
        fetch.assert_called_once_with(ORIGIN + "/")
        first, other = (item.raw for item in batch.items)
        self.assertEqual(other["description"], "Other description")
        self.assertNotIn("ocr_provenance", other)
        return first

    @unittest.skipUnless(form_ocr.local_form_ocr_capability(), "Requires Linux Tesseract")
    def test_only_description_image_is_recognized(self):
        with patch.object(form_ocr, "_run_tool", wraps=form_ocr._run_tool) as tool:
            first = self._collect('alt=""')
        tool.assert_called_once()
        self.assertEqual(first["description"], "Build reliable systems")
        self.assertEqual(first["ocr_provenance"]["engine"], "tesseract")
        self.assertGreaterEqual(first["ocr_provenance"]["confidence_min"], 70)

    def test_accessible_image_bypasses_ocr(self):
        with patch.object(form_ocr, "recognize_source_image", side_effect=AssertionError) as recognize:
            first = self._collect('alt="Structured description"')
        recognize.assert_not_called()
        self.assertEqual(first["description"], "Structured description")
        self.assertNotIn("ocr_provenance", first)
