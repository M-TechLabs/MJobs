"""Deterministic synthetic contract for SmartRecruiters form semantics (MJ-REQ-224 / #225).

Reconciles MJ-REQ-224 against the registered ``smartrecruiters`` adapter,
exercising ``analyze_page`` -> ``analyze_form_page`` -> ``analyze_controls`` ->
``requires_human_review`` with an in-process synthetic Page fixture (no
Playwright runtime, no network, and no real submissions).
"""
from __future__ import annotations

from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.smartrecruiters import SmartRecruitersApplicationAdapter
from services.applications.form_review_providers import analyze_application_form
from services.applications.provider_registry import capabilities, get_provider, normalize_route
from workers.operations import OperationCancelled, OperationTimedOut


CANONICAL_URL = "https://jobs.smartrecruiters.com/ExampleCo/743999123456789-Software-Engineer?source=fixture"
NORMALIZED_URL = "https://jobs.smartrecruiters.com/exampleco/743999123456789-Software-Engineer"


class _FakeLocator:
    def __init__(self, *, count: int = 0, controls: list[dict] | None = None):
        self._count = count
        self._controls = controls if controls is not None else []
        self.first = self

    def count(self) -> int:
        return self._count

    def evaluate(self, _script: str, *_args, **_kwargs) -> list[dict]:
        return list(self._controls)


class _FakeSmartRecruitersPage:
    """Minimal in-process Page fixture without Playwright runtime."""

    def __init__(
        self,
        *,
        url: str = NORMALIZED_URL,
        form_count: int = 1,
        controls: list[dict] | None = None,
        challenge_selectors: tuple[str, ...] = (),
    ):
        self.url = url
        self._form_count = form_count
        self._controls = controls if controls is not None else []
        self._challenge_selectors = challenge_selectors

    def locator(self, selector: str) -> _FakeLocator:
        if selector == "form":
            return _FakeLocator(count=self._form_count, controls=self._controls)
        matched = any(token in selector for token in self._challenge_selectors)
        return _FakeLocator(count=1 if matched else 0)


class SmartRecruitersContractGap225Tests(unittest.TestCase):
    def setUp(self):
        self.adapter = get_provider("smartrecruiters")

    def test_registry_capabilities_route_and_static_analysis_boundary(self):
        self.assertIsInstance(self.adapter, SmartRecruitersApplicationAdapter)
        declared = capabilities("smartrecruiters")
        self.assertEqual(declared, {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_field_fill": True,
            "mock_fixture_confirmation": True,
            "mock_fixture_upload": True,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        })
        self.assertFalse(declared.get("confirmation", False))

        normalized = normalize_route(
            "smartrecruiters",
            {"provider": "smartrecruiters", "url": CANONICAL_URL},
        )
        self.assertEqual(normalized, {
            "provider": "smartrecruiters",
            "tenant": "exampleco",
            "requisition": "743999123456789",
            "url": NORMALIZED_URL,
        })
        self.assertEqual(
            analyze_application_form(
                "smartrecruiters",
                '<form><input name="email" type="email"></form>',
                route_url=NORMALIZED_URL,
            ),
            {
                "status": "REVIEW_REQUIRED",
                "reason": "DOM_INSPECTION_REQUIRED",
                "fields": [],
            },
        )

    def test_standard_contact_controls_pass_without_human_review(self):
        controls = [
            {
                "tag": "input",
                "labels": [],
                "name": "full_name",
                "id": "sr-full-name",
                "placeholder": "Full name",
                "aria_label": "Full name",
                "input_type": "text",
                "nearby_text": None,
                "section_heading": None,
                "fieldset_legend": None,
                "unsafe_text_context": False,
                "options": [],
            },
            {
                "tag": "input",
                "labels": [],
                "name": "email",
                "id": "sr-email",
                "placeholder": "Email address",
                "aria_label": "Email address",
                "input_type": "email",
                "nearby_text": None,
                "section_heading": None,
                "fieldset_legend": None,
                "unsafe_text_context": False,
                "options": [],
            },
            {
                "tag": "input",
                "labels": [],
                "name": "phone",
                "id": "sr-phone",
                "placeholder": "Phone number",
                "aria_label": "Phone number",
                "input_type": "tel",
                "nearby_text": None,
                "section_heading": None,
                "fieldset_legend": None,
                "unsafe_text_context": False,
                "options": [],
            },
        ]
        page = _FakeSmartRecruitersPage(controls=controls)

        with (
            patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
            patch("socket.socket", side_effect=AssertionError("network forbidden")),
            patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
        ):
            analysis = self.adapter.analyze_page(page)

        self.assertEqual(analysis["status"], "PASS")
        self.assertIsNone(analysis["reason"])
        self.assertEqual(
            [field["semantic_field_id"] for field in analysis["fields"]],
            ["full_name", "email", "phone"],
        )
        self.assertTrue(all(field["sensitivity"] == "STANDARD" for field in analysis["fields"]))
        self.assertTrue(all(field["ambiguous"] is False for field in analysis["fields"]))
        self.assertFalse(self.adapter.requires_human_review(analysis))

    def test_resume_upload_sensitive_and_credential_questions_require_human_review(self):
        resume_controls = [
            {
                "tag": "input",
                "labels": [],
                "name": "email",
                "id": "sr-email",
                "placeholder": None,
                "aria_label": "Email address",
                "input_type": "email",
                "unsafe_text_context": False,
                "options": [],
            },
            {
                "tag": "input",
                "labels": [],
                "name": "resume",
                "id": "sr-resume",
                "placeholder": None,
                "aria_label": "Resume",
                "input_type": "file",
                "unsafe_text_context": False,
                "options": [],
            },
        ]
        sensitive_controls = [
            {
                "tag": "input",
                "labels": [],
                "name": "email",
                "id": "sr-email",
                "placeholder": None,
                "aria_label": "Email address",
                "input_type": "email",
                "unsafe_text_context": False,
                "options": [],
            },
            {
                "tag": "select",
                "labels": [],
                "name": "veteran_status",
                "id": "sr-veteran",
                "placeholder": None,
                "aria_label": "Veteran status",
                "input_type": None,
                "unsafe_text_context": False,
                "options": ["Prefer not to say"],
            },
        ]
        credential_controls = [
            {
                "tag": "input",
                "labels": [],
                "name": "account_password",
                "id": "sr-password",
                "placeholder": None,
                "aria_label": "Password",
                "input_type": "password",
                "unsafe_text_context": False,
                "options": [],
            },
        ]

        resume_analysis = self.adapter.analyze_page(
            _FakeSmartRecruitersPage(controls=resume_controls)
        )
        self.assertEqual(resume_analysis["status"], "PASS")
        self.assertEqual(resume_analysis["fields"][1]["semantic_field_id"], "resume_upload")
        self.assertEqual(resume_analysis["fields"][1]["sensitivity"], "SENSITIVE")
        self.assertFalse(resume_analysis["fields"][1]["offline_eligible"])
        self.assertTrue(self.adapter.requires_human_review(resume_analysis))

        sensitive_analysis = self.adapter.analyze_page(
            _FakeSmartRecruitersPage(controls=sensitive_controls)
        )
        self.assertEqual(sensitive_analysis["status"], "PASS")
        self.assertEqual(sensitive_analysis["fields"][1]["sensitivity"], "SENSITIVE")
        self.assertFalse(sensitive_analysis["fields"][1]["offline_eligible"])
        self.assertTrue(self.adapter.requires_human_review(sensitive_analysis))

        credential_analysis = self.adapter.analyze_page(
            _FakeSmartRecruitersPage(controls=credential_controls)
        )
        self.assertEqual(credential_analysis["status"], "PASS")
        self.assertEqual(credential_analysis["fields"][0]["sensitivity"], "CREDENTIAL")
        self.assertFalse(credential_analysis["fields"][0]["offline_eligible"])
        self.assertTrue(self.adapter.requires_human_review(credential_analysis))

    def test_fail_closed_boundaries_for_ambiguity_unsafe_text_values_forms_and_challenges(self):
        cases = [
            (
                "ambiguous_duplicate_id",
                _FakeSmartRecruitersPage(controls=[
                    {
                        "tag": "input",
                        "name": "first_name",
                        "id": "dup-id",
                        "aria_label": "First name",
                        "input_type": "text",
                        "unsafe_text_context": False,
                        "options": [],
                    },
                    {
                        "tag": "input",
                        "name": "last_name",
                        "id": "dup-id",
                        "aria_label": "Last name",
                        "input_type": "text",
                        "unsafe_text_context": False,
                        "options": [],
                    },
                ]),
                "AMBIGUOUS_CONTROL_IDENTITY",
            ),
            (
                "unsafe_text_context",
                _FakeSmartRecruitersPage(controls=[
                    {
                        "tag": "input",
                        "name": "email",
                        "id": "sr-email",
                        "aria_label": "Email",
                        "input_type": "email",
                        "unsafe_text_context": True,
                        "options": [],
                    },
                ]),
                "UNSAFE_TEXT_CONTEXT",
            ),
            (
                "forbidden_value_metadata",
                _FakeSmartRecruitersPage(controls=[
                    {
                        "tag": "input",
                        "name": "email",
                        "id": "sr-email",
                        "input_type": "email",
                        "value": "applicant@example.invalid",
                    },
                ]),
                "FORBIDDEN_VALUE_METADATA",
            ),
            (
                "no_form",
                _FakeSmartRecruitersPage(form_count=0),
                "NO_FORM",
            ),
            (
                "multiple_forms",
                _FakeSmartRecruitersPage(form_count=2),
                "AMBIGUOUS_FORM",
            ),
            (
                "challenge_widget",
                _FakeSmartRecruitersPage(challenge_selectors=("turnstile",)),
                "CHALLENGE_PROTECTED_FORM",
            ),
            (
                "untrusted_origin",
                _FakeSmartRecruitersPage(url="https://jobs.smartrecruiters.com.attacker.test/exampleco/743999123456789"),
                "UNTRUSTED_FORM_ORIGIN",
            ),
        ]

        for label, page, expected_reason in cases:
            with self.subTest(case=label):
                analysis = self.adapter.analyze_page(page)
                self.assertEqual(analysis["status"], "UNKNOWN")
                self.assertEqual(analysis["reason"], expected_reason)
                self.assertTrue(self.adapter.requires_human_review(analysis))

    def test_operation_control_exceptions_propagate_without_masking(self):
        page = _FakeSmartRecruitersPage(controls=[
            {
                "tag": "input",
                "name": "email",
                "id": "sr-email",
                "input_type": "email",
                "unsafe_text_context": False,
                "options": [],
            },
        ])

        def cancel_check():
            raise OperationCancelled("worker cancelled")

        def timeout_check():
            raise OperationTimedOut("deadline expired")

        with self.assertRaises(OperationCancelled):
            self.adapter.analyze_page(page, check=cancel_check)
        with self.assertRaises(OperationTimedOut):
            self.adapter.analyze_page(page, check=timeout_check)


if __name__ == "__main__":
    unittest.main()
