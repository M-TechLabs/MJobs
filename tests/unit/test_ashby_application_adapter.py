"""Synthetic contract tests for the review-first Ashby application adapter."""
import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.ashby import AshbyApplicationAdapter


_FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "ashby_adapter"
_PRIVATE_MARKERS = (
    "PRIVATE_NAME",
    "PRIVATE_EMAIL",
    "PRIVATE_PHONE",
    "PRIVATE_URL",
    "PRIVATE_ANSWER",
    "PRIVATE_PASSWORD",
    "PRIVATE_SITEKEY",
    "Why do you want to work here?",
    "Email address",
    "Password",
    "Phone number",
    "LinkedIn profile",
)
_FIXTURE_EXPECTED = {
    "ashby_standard_form.html": {
        "status": "ANALYZED",
        "reason": None,
        "fields": [
            {
                "id": "full_name", "name": "full_name", "type": "text",
                "required": True, "review_reason": None,
            },
            {
                "id": "email", "name": "email", "type": "email",
                "required": True, "review_reason": None,
            },
            {
                "id": "phone", "name": "phone", "type": "tel",
                "required": False, "review_reason": None,
            },
            {
                "id": "linkedin", "name": "linkedin", "type": "url",
                "required": False, "review_reason": None,
            },
        ],
    },
    "ashby_custom_question.html": {
        "status": "REVIEW_REQUIRED",
        "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        "fields": [{
            "id": "custom_q", "name": "custom_q", "type": "textarea",
            "required": True, "review_reason": "UNKNOWN_QUESTION",
        }],
    },
    "ashby_credential_form.html": {
        "status": "REVIEW_REQUIRED",
        "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        "fields": [{
            "id": "password", "name": "password", "type": "password",
            "required": False, "review_reason": "CREDENTIAL_FIELD",
        }],
    },
    "ashby_challenge_form.html": {
        "status": "REVIEW_REQUIRED",
        "reason": "CHALLENGE_PROTECTED",
        "fields": [],
    },
    "ashby_malformed_form.html": {
        "status": "REVIEW_REQUIRED",
        "reason": "MARKUP_PARSE_FAILED",
        "fields": [],
    },
}


def _offline_sentinels():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class _AshbySyntheticLocator:
    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    @property
    def first(self):
        return self

    def count(self):
        self._page.reads.append(("count", self._selector))
        return self._page.form_count if self._selector == "form" else self._page.challenge_count

    def evaluate(self, script, *args, **kwargs):
        if "willValidate" in script:
            self._page.reads.append(("evaluate", "validity"))
            return list(self._page.validity)
        self._page.reads.append(("evaluate", "metadata"))
        return list(self._page.controls)

    def _forbidden(self, *args, **kwargs):
        raise AssertionError("adapter attempted a mutating browser action")

    fill = click = check = set_input_files = select_option = press = _forbidden


class _AshbySyntheticPage:
    def __init__(self, controls, validity, *, form_count=1, challenge_count=0):
        self.controls = list(controls)
        self.validity = list(validity)
        self.form_count = form_count
        self.challenge_count = challenge_count
        self.reads = []

    def locator(self, selector):
        return _AshbySyntheticLocator(self, selector)


def _ashby_control(name, input_type="text", *, tag="input", aria_label=None):
    return {
        "tag": tag,
        "labels": [],
        "name": name,
        "id": name,
        "placeholder": None,
        "aria_label": aria_label,
        "input_type": input_type if tag == "input" else None,
        "nearby_text": None,
        "section_heading": None,
        "fieldset_legend": None,
        "unsafe_text_context": False,
        "options": [],
    }


class AshbyApplicationAdapterTests(unittest.TestCase):
    route = "https://jobs.ashbyhq.com/example/engineering-123"

    def setUp(self):
        self.adapter = AshbyApplicationAdapter()

    def test_declares_only_route_review_and_owned_fixture_capabilities(self):
        self.assertEqual(self.adapter.capabilities(), {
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

    def test_normalizes_strict_ashby_job_route_and_checks_supplied_identity(self):
        normalized = self.adapter.normalize_route({
            "provider": "ASHBY",
            "url": "https://JOBS.ASHBYHQ.COM/Example/Engineering-123?source=fixture",
            "tenant": "example",
            "requisition": "engineering-123",
        })
        ascii_case_variant = self.adapter.normalize_route({
            "provider": "ashby",
            "url": self.route,
            "tenant": "EXAMPLE",
            "requisition": "ENGINEERING-123",
        })

        self.assertEqual(normalized, {
            "provider": "ashby",
            "tenant": "example",
            "requisition": "engineering-123",
            "url": self.route,
        })
        self.assertEqual(ascii_case_variant, normalized)

    def test_rejects_unicode_casefold_aliases_in_supplied_route_metadata(self):
        invalid_metadata = [
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/k/job", "tenant": "K"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/longs/job", "tenant": "longſ"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/k", "requisition": "K"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/longs", "requisition": "longſ"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/i/job", "tenant": "İ"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/i/job", "tenant": "ı"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/i", "requisition": "İ"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/i", "requisition": "ı"},
        ]

        for route in invalid_metadata:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))

    def test_rejects_unsafe_origins_route_shapes_and_mismatched_identity(self):
        invalid = [
            {"provider": "lever", "url": self.route},
            {"provider": "ashby", "url": "http://jobs.ashbyhq.com/example/job"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com.attacker.test/example/job"},
            {"provider": "ashby", "url": "https://user@jobs.ashbyhq.com/example/job"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com:443/example/job"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/job/extra"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/job#fragment"},
            {"provider": "ashby", "url": self.route, "tenant": "other"},
            {"provider": "ashby", "url": self.route, "requisition": "other"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/%2f/job"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/Kelvin/job"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/longſ/job"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/dottedİ/job"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/dotlessı/job"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/kelvinK"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/longſ"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/dottedİ"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/dotlessı"},
            {"provider": "ashby", "url": "https://jobs.ashbyhq.com/" + "a" * 2050},
            None,
        ]

        for route in invalid:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))

    def test_analyzes_known_static_fields_without_returning_values_or_prompt_copy(self):
        markup = (
            '<form><label for="email">Email address</label>'
            '<input id="email" name="email" type="email" required value="PRIVATE_VALUE">'
            '</form>'
        )

        report = self.adapter.analyze_form(markup, route_url=self.route)

        self.assertEqual(report, {
            "status": "ANALYZED",
            "reason": None,
            "fields": [{
                "id": "email", "name": "email", "type": "email",
                "required": True, "review_reason": None,
            }],
        })
        self.assertNotIn("PRIVATE_VALUE", json.dumps(report))
        self.assertNotIn("Email address", json.dumps(report))

    def test_unicode_casefold_alias_in_visible_label_requires_human_review(self):
        markup = (
            '<form><label for="email">email addreſs</label>'
            '<input id="email" name="email" type="email"></form>'
        )

        report = self.adapter.analyze_form(markup, route_url=self.route)

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
        self.assertNotIn("email addreſs", json.dumps(report))

    def test_unicode_casefold_alias_in_placeholder_without_label_requires_review(self):
        markup = (
            '<form><input id="email" name="email" type="email" '
            'placeholder="email addreſs"></form>'
        )

        report = self.adapter.analyze_form(markup, route_url=self.route)

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
        self.assertNotIn("email addreſs", json.dumps(report))

    def test_unknown_sensitive_challenge_and_malformed_forms_fail_closed(self):
        cases = [
            ('<form><label for="q">Describe your work authorization</label>'
             '<textarea id="q" name="q">PRIVATE_ANSWER</textarea></form>',
             "FORM_REQUIRES_HUMAN_REVIEW"),
            ('<form><input id="email" name="email" type="email">'
             '<input id="ssn" name="ssn"></form>', "FORM_REQUIRES_HUMAN_REVIEW"),
            ('<form><div class="cf-turnstile">PRIVATE_CHALLENGE</div>'
             '<input id="email" name="email" type="email"></form>', "CHALLENGE_PROTECTED"),
            ('<input id="email" name="email" type="email">', "NO_FORM"),
        ]

        for markup, reason in cases:
            with self.subTest(reason=reason):
                report = self.adapter.analyze_form(markup, route_url=self.route)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], reason)
                for secret in ("PRIVATE_ANSWER", "PRIVATE_CHALLENGE", "work authorization"):
                    self.assertNotIn(secret, json.dumps(report))

    def test_raw_text_and_self_closing_markup_never_leak_applicant_values(self):
        probes = {
            "textarea markup": (
                '<form><textarea name="cover">PRIVATE_ANSWER <input '
                'id="PRIVATE_ID" name="PRIVATE_NAME" value="PRIVATE_VALUE">'
                '</textarea><input id="email" name="email" type="email"></form>',
                "REVIEW_REQUIRED", "FORM_REQUIRES_HUMAN_REVIEW",
                ["cover", "email"],
            ),
            "self-closing textarea": (
                '<form><textarea name="cover"/><input id="PRIVATE_ID" '
                'name="PRIVATE_NAME"><input id="email" name="email" '
                'type="email"></form>',
                "REVIEW_REQUIRED", "MARKUP_PARSE_FAILED", [],
            ),
            "wrapped-label textarea": (
                '<form><label>Cover letter <textarea name="cover">'
                'PRIVATE_ANSWER</textarea></label><input id="email" '
                'name="email" type="email"></form>',
                "REVIEW_REQUIRED", "FORM_REQUIRES_HUMAN_REVIEW",
                ["cover", "email"],
            ),
            "raw title": (
                '<form><title><input id="PRIVATE_ID" name="PRIVATE_NAME">'
                '</title><input id="email" name="email" type="email"></form>',
                "ANALYZED", None, ["email"],
            ),
            "raw xmp": (
                '<form><xmp><input id="PRIVATE_ID" name="PRIVATE_NAME"></xmp>'
                '<input id="email" name="email" type="email"></form>',
                "ANALYZED", None, ["email"],
            ),
            "raw iframe": (
                '<form><iframe><input id="PRIVATE_ID" name="PRIVATE_NAME">'
                '</iframe><input id="email" name="email" type="email"></form>',
                "ANALYZED", None, ["email"],
            ),
            "self-closing style": (
                '<form><style/><input id="PRIVATE_ID" name="PRIVATE_NAME">'
                '<input id="email" name="email" type="email"></form>',
                "REVIEW_REQUIRED", "MARKUP_PARSE_FAILED", [],
            ),
        }

        for name, (markup, status, reason, names) in probes.items():
            with self.subTest(name=name):
                report = self.adapter.analyze_form(markup, route_url=self.route)
                self.assertEqual(report["status"], status)
                self.assertEqual(report["reason"], reason)
                self.assertEqual([field["name"] for field in report["fields"]], names)
                serialized = json.dumps(report)
                for secret in (
                    "PRIVATE_ANSWER", "PRIVATE_ID", "PRIVATE_NAME", "PRIVATE_VALUE",
                ):
                    self.assertNotIn(secret, serialized)

    def test_malformed_raw_text_comments_and_nested_markup_never_leak_values(self):
        raw_tags = (
            "textarea", "title", "xmp", "iframe", "noembed", "noframes",
            "style", "script", "noscript", "template",
        )
        malformed = (
            ("space", "</ {tag}>"),
            ("vt", "</{tag}\x0b>"),
            ("nul", "</{tag}\x00>"),
            ("attr", '</{tag} attr=">">'),
        )
        probes = []
        for tag in raw_tags:
            for variant, template in malformed:
                markup = (
                    f'<form><{tag} name="cover">PRIVATE_ANSWER '
                    f'{template.format(tag=tag)}'
                    f'<input id="PRIVATE_ID" name="PRIVATE_NAME"></{tag}>'
                    '<input id="email" name="email" type="email"></form>'
                )
                probes.append((f"{tag}_{variant}", markup, tag, variant))
        comment_cases = (
            (
                "comment_dash_space",
                '<form><!-- -- ><input id="PRIVATE_ID" name="PRIVATE_NAME">-->'
                '<input id="email" name="email" type="email"></form>',
            ),
            (
                "comment_unclosed",
                '<form><!-- unclosed <input id="PRIVATE_ID" name="PRIVATE_NAME">',
            ),
            (
                "nested_template",
                '<form><template><template></template><input id="PRIVATE_ID" '
                'name="PRIVATE_NAME"></template>'
                '<input id="email" name="email" type="email"></form>',
            ),
            (
                "nested_noscript",
                '<form><noscript><noscript></noscript><input id="PRIVATE_ID" '
                'name="PRIVATE_NAME"></noscript>'
                '<input id="email" name="email" type="email"></form>',
            ),
            (
                "script_escaped",
                '<form><script><!-- escaped <input id="PRIVATE_ID" '
                'name="PRIVATE_NAME"> --></script>'
                '<input id="email" name="email" type="email"></form>',
            ),
        )
        for name, markup in comment_cases:
            probes.append((name, markup, None, None))

        for name, markup, tag, variant in probes:
            with self.subTest(name=name):
                report = self.adapter.analyze_form(markup, route_url=self.route)
                serialized = json.dumps(report)
                for secret in (
                    "PRIVATE_ANSWER", "PRIVATE_ID", "PRIVATE_NAME", "PRIVATE_VALUE",
                ):
                    self.assertNotIn(secret, serialized)
                if tag is None or tag in {"noscript", "template"} or variant == "attr":
                    self.assertEqual(report["status"], "REVIEW_REQUIRED")
                    self.assertEqual(report["reason"], "MARKUP_PARSE_FAILED")
                    self.assertEqual(report["fields"], [])
                elif tag == "textarea":
                    self.assertEqual(report["status"], "REVIEW_REQUIRED")
                    self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                    self.assertEqual(
                        [field["name"] for field in report["fields"]],
                        ["cover", "email"],
                    )
                else:
                    self.assertEqual(report["status"], "ANALYZED")
                    self.assertIsNone(report["reason"])
                    self.assertEqual(
                        [field["name"] for field in report["fields"]],
                        ["email"],
                    )

    def test_custom_prompt_combinations_require_review_and_known_contacts_pass(self):
        blocked = (
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'placeholder="Why do you want to work here?"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'aria-label="Why do you want to work here?"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" placeholder="Email" '
            'aria-label="Why do you want to work here?"></form>',
            '<form><input id="email" name="email" type="email" '
            'placeholder="Why do you want to work here?"></form>',
            '<form><input id="email" name="email" type="email" aria-label="Email" '
            'placeholder="Why do you want to work here?"></form>',
        )
        for markup in blocked:
            with self.subTest(markup=markup):
                report = self.adapter.analyze_form(markup, route_url=self.route)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                self.assertEqual(report["fields"][0]["review_reason"],
                                 "UNKNOWN_QUESTION")
                self.assertNotIn("Why do you want to work here?",
                                 json.dumps(report))
        allowed = (
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" placeholder="Email" '
            'aria-label="Email address"></form>',
            '<form><input id="email" name="email" type="email" '
            'placeholder="Email" aria-label="Email address"></form>',
        )
        for markup in allowed:
            with self.subTest(markup=markup):
                report = self.adapter.analyze_form(markup, route_url=self.route)
                self.assertEqual(report["status"], "ANALYZED")
                self.assertIsNone(report["fields"][0]["review_reason"])
        base = {
            "tag": "input", "input_type": "email", "name": "email",
            "sensitivity": "STANDARD", "ambiguous": False,
        }
        for field in (
            {**base, "labels": ["Email"],
             "aria_label": "Why do you want to work here?"},
            {**base, "labels": ["Email"],
             "placeholder": "Why do you want to work here?"},
            {**base, "labels": ["Email"], "placeholder": "Email",
             "aria_label": "Why do you want to work here?"},
            {**base, "aria_label": "Email",
             "placeholder": "Why do you want to work here?"},
        ):
            with self.subTest(field=field):
                self.assertTrue(self.adapter.requires_human_review({
                    "status": "PASS", "fields": [field],
                }))
        self.assertFalse(self.adapter.requires_human_review({
            "status": "PASS",
            "fields": [{**base, "labels": ["Email"], "placeholder": "Email",
                        "aria_label": "Email address"}],
        }))

    def test_unsupported_route_and_invalid_markup_return_fixed_value_free_reports(self):
        self.assertEqual(self.adapter.analyze_form(
            "<form></form>", route_url="https://jobs.ashbyhq.com.attacker.test/example/job",
        ), {"status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": []})
        self.assertEqual(self.adapter.analyze_form(
            object(), route_url=self.route,
        ), {"status": "REVIEW_REQUIRED", "reason": "ANALYSIS_FAILED", "fields": []})

    def test_requires_human_review_fails_closed_on_unknown_sensitive_and_non_pass(self):
        self.assertTrue(self.adapter.requires_human_review(None))
        self.assertTrue(self.adapter.requires_human_review({"status": "UNKNOWN", "fields": []}))
        self.assertTrue(self.adapter.requires_human_review({
            "status": "PASS",
            "fields": [{
                "tag": "input", "name": "email", "aria_label": "Custom question",
                "input_type": "email", "sensitivity": "STANDARD", "ambiguous": False,
            }],
        }))
        self.assertTrue(self.adapter.requires_human_review({
            "status": "PASS",
            "fields": [{
                "tag": "input", "name": "ssn", "aria_label": "SSN",
                "input_type": "text", "sensitivity": "SENSITIVE", "ambiguous": False,
            }],
        }))
        self.assertFalse(self.adapter.requires_human_review({
            "status": "PASS",
            "fields": [{
                "tag": "input", "name": "email", "aria_label": "Email",
                "input_type": "email", "sensitivity": "STANDARD", "ambiguous": False,
            }],
        }))

    def test_deterministic_fixtures_produce_repeatable_value_free_contract_reports(self):
        self.assertTrue(_FIXTURE_DIR.is_dir())
        self.assertEqual(
            {path.name for path in _FIXTURE_DIR.glob("*.html")},
            set(_FIXTURE_EXPECTED),
        )
        first, second, browser = _offline_sentinels()
        with first, second, browser:
            for name, expected in _FIXTURE_EXPECTED.items():
                with self.subTest(fixture=name):
                    markup = (_FIXTURE_DIR / name).read_text(encoding="utf-8")
                    report = self.adapter.analyze_form(markup, route_url=self.route)
                    repeat = self.adapter.analyze_form(markup, route_url=self.route)
                    self.assertEqual(report, expected)
                    self.assertEqual(report, repeat)
                    serialized = json.dumps(report, sort_keys=True)
                    for marker in _PRIVATE_MARKERS:
                        self.assertNotIn(marker, serialized)
                    for field in report["fields"]:
                        self.assertEqual(
                            set(field),
                            {"id", "name", "type", "required", "review_reason"},
                        )
                        self.assertNotIn("value", field)

    def test_capability_declaration_matches_implemented_surface_and_absent_actions(self):
        declared = self.adapter.capabilities()
        self.assertIsInstance(declared, dict)
        self.assertTrue(declared)
        self.assertTrue(all(type(value) is bool for value in declared.values()))
        self.assertIs(declared["route_normalization"], True)
        self.assertIs(declared["form_metadata_extraction"], True)
        self.assertIs(declared["human_review_for_uncertainty"], True)
        self.assertIs(
            declared["mock_fixture_upload"],
            callable(getattr(self.adapter, "upload_mock_fixture_documents", None)),
        )
        for capability in (
            "document_upload",
            "live_form_interaction",
            "submission",
            "autofill",
            "confirmation",
        ):
            self.assertIs(declared.get(capability, False), False, capability)
        for method in ("analyze_page", "validate_page", "upload_mock_fixture_documents"):
            self.assertTrue(callable(getattr(self.adapter, method, None)), method)
        for method in ("fill", "click", "set_input_files", "submit", "confirm"):
            self.assertFalse(callable(getattr(self.adapter, method, None)), method)

    def test_fixture_upload_rejects_public_ashby_origin_before_page_inspection(self):
        page = type("PublicAshbyPage", (), {"url": self.route})()
        checks = []
        with self.assertRaisesRegex(ValueError, "^GREENHOUSE_FIXTURE_ORIGIN_REQUIRED$"):
            self.adapter.upload_mock_fixture_documents(
                page, object(), object(), check=lambda: checks.append("check"),
            )
        self.assertEqual(checks, ["check"])

    def test_inherited_dom_analysis_and_validation_are_value_free_and_fail_closed(self):
        page = _AshbySyntheticPage(
            [_ashby_control("email", "email", aria_label="Email")],
            [{"validates": True, "valid": True}],
        )
        analysis = self.adapter.analyze_page(page)
        self.assertEqual(analysis["status"], "PASS")
        self.assertFalse(self.adapter.requires_human_review(analysis))
        self.assertEqual(
            self.adapter.validate_page(page, analysis),
            {"status": "PASS", "reason": None},
        )
        self.assertNotIn("PRIVATE", json.dumps(analysis))
        self.assertTrue(all(mode in {"count", "evaluate"} for mode, _ in page.reads))

        invalid = _AshbySyntheticPage(
            [_ashby_control("email", "email", aria_label="Email")],
            [{"validates": True, "valid": False}],
        )
        invalid_analysis = self.adapter.analyze_page(invalid)
        self.assertEqual(
            self.adapter.validate_page(invalid, invalid_analysis),
            {"status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID"},
        )

        changed = _AshbySyntheticPage(
            [_ashby_control("email", "email", aria_label="Email")],
            [{"validates": True, "valid": True}],
        )
        previous = self.adapter.analyze_page(changed)
        changed.controls.append(_ashby_control("full_name", "text", aria_label="Full name"))
        self.assertEqual(
            self.adapter.validate_page(changed, previous),
            {"status": "UNKNOWN", "reason": "FORM_CHANGED"},
        )

        custom = _AshbySyntheticPage(
            [
                _ashby_control("email", "email", aria_label="Email"),
                _ashby_control(
                    "custom_q", tag="textarea", aria_label="Why do you want to work here?",
                ),
            ],
            [{"validates": True, "valid": True}, {"validates": True, "valid": True}],
        )
        custom_analysis = self.adapter.analyze_page(custom)
        self.assertEqual(custom_analysis["status"], "PASS")
        self.assertTrue(self.adapter.requires_human_review(custom_analysis))
        self.assertEqual(
            self.adapter.validate_page(custom, custom_analysis),
            {"status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW"},
        )


if __name__ == "__main__":
    unittest.main()
