"""Synthetic normal-entrypoint contract for BambooHR (MJ-REQ-122.A09 / #354).

This proves registry dispatch and the application-form analysis boundary. ATS
detection and posting collection are separate capabilities; neither grants
form interaction, document upload, or submission.
"""
from __future__ import annotations

import unittest
from subprocess import Popen
from unittest.mock import patch

from services.applications.form_review_providers import analyze_application_form
from services.applications.provider_registry import capabilities, get_provider, normalize_route


class BambooHRAdapter354Tests(unittest.TestCase):
    def test_registered_route_is_recognized_but_form_analysis_fails_closed(self):
        route_url = "https://Acme.bamboohr.com/careers/12345?source=synthetic"
        form = (
            "<form><label>What is your current salary?</label>"
            "<textarea>SYNTHETIC_PRIVATE_ANSWER</textarea></form>"
        )
        with (
            patch("socket.create_connection", side_effect=AssertionError("egress forbidden")),
            patch("socket.socket", side_effect=AssertionError("egress forbidden")),
            patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
        ):
            self.assertIsNotNone(get_provider("bamboohr"))
            self.assertEqual(normalize_route("bamboohr", {
                "provider": "bamboohr", "url": route_url,
            }), {
                "provider": "bamboohr", "tenant": "acme", "requisition": "12345",
                "url": "https://acme.bamboohr.com/careers/12345",
            })
            self.assertEqual(capabilities("bamboohr"), {
                "route_normalization": True,
                "form_metadata_extraction": False,
                "human_review_for_uncertainty": True,
                "mock_fixture_upload": False,
                "document_upload": False,
                "live_form_interaction": False,
                "submission": False,
            })
            report = analyze_application_form(
                "bamboohr", form,
                route_url="https://acme.bamboohr.com/careers/12345",
            )

        self.assertEqual(report, {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_SEMANTICS_UNSUPPORTED",
            "fields": [],
        })
        self.assertNotIn("SYNTHETIC_PRIVATE_ANSWER", repr(report))
        self.assertNotIn("current salary", repr(report))


if __name__ == "__main__":
    unittest.main()
