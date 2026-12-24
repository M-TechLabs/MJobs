"""Synthetic contract tests for the review-first SmartRecruiters application adapter."""
from __future__ import annotations

import copy
from html.parser import HTMLParser
import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.smartrecruiters import SmartRecruitersApplicationAdapter
from services.applications.form_review_providers import analyze_application_form
from services.applications.provider_registry import (
    capabilities,
    get_provider,
    normalize_route,
)
from workers.operations import (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
)


_FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "smartrecruiters_adapter"
_EXPECTED = json.loads(
    (_FIXTURE_DIR / "expected_reports.json").read_text(encoding="utf-8")
)
_ROUTE = _EXPECTED["fixture_route"]
_PRIVATE_MARKERS = (
    "PRIVATE_NAME_MJ_REQ_122_A04",
    "PRIVATE_EMAIL_MJ_REQ_122_A04",
    "PRIVATE_PHONE_MJ_REQ_122_A04",
    "PRIVATE_ANSWER_MJ_REQ_122_A04",
    "PRIVATE_PASSWORD_MJ_REQ_122_A04",
    "PRIVATE_OPTION_MJ_REQ_122_A04",
    "PRIVATE_SITEKEY_MJ_REQ_122_A04",
)
_CHALLENGE_MARKERS = (
    "captcha",
    "challenges.cloudflare.com",
    "turnstile",
    "arkoselabs.com",
    "funcaptcha",
    "hcaptcha",
    "datadome",
    "geetest",
    "data-sitekey",
    "cf-chl",
)
_EXPECTED_CAPABILITIES = {
    "route_normalization": True,
    "form_metadata_extraction": True,
    "human_review_for_uncertainty": True,
    "mock_fixture_field_fill": True,
    "mock_fixture_confirmation": True,
    "mock_fixture_upload": True,
    "document_upload": False,
    "live_form_interaction": False,
    "submission": False,
}
_ABSENT_ACTIONS = (
    "fill",
    "click",
    "set_input_files",
    "select_option",
    "press",
    "submit",
    "confirm",
)


def _offline_sentinels():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class _FixtureDomParser(HTMLParser):
    """Build value-free DOM metadata from a synthetic fixture without values."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.form_count = 0
        self.form_depth = 0
        self.controls = []
        self.current_select = None
        self.in_option = False
        self.option_text = []
        self.in_label = False
        self.label_for = None
        self.label_text = []
        self.labels = {}

    def handle_starttag(self, tag, attrs):
        attributes = {key.lower(): value for key, value in attrs}
        if tag == "form":
            self.form_count += 1
            self.form_depth += 1
        elif tag == "label":
            self.in_label = True
            self.label_for = attributes.get("for")
            self.label_text = []
        elif tag in {"input", "select", "textarea"} and self.form_depth:
            input_type = None
            if tag == "input":
                input_type = attributes.get("type", "text")
            self.controls.append({
                "tag": tag,
                "labels": [],
                "name": attributes.get("name"),
                "id": attributes.get("id"),
                "placeholder": attributes.get("placeholder"),
                "aria_label": attributes.get("aria-label"),
                "input_type": input_type,
                "nearby_text": None,
                "section_heading": None,
                "fieldset_legend": None,
                "unsafe_text_context": False,
                "options": [],
            })
            if tag == "select":
                self.current_select = self.controls[-1]
        elif tag == "option" and self.current_select is not None:
            self.in_option = True
            self.option_text = []

    def handle_data(self, data):
        if self.in_label:
            self.label_text.append(data)
        if self.in_option:
            self.option_text.append(data)

    def handle_endtag(self, tag):
        if tag == "form":
            self.form_depth -= 1
        elif tag == "label":
            text = " ".join("".join(self.label_text).split())
            if self.label_for:
                self.labels[self.label_for] = text
            self.in_label = False
            self.label_for = None
            self.label_text = []
        elif tag == "select":
            self.current_select = None
        elif tag == "option":
            if self.current_select is not None:
                self.current_select["options"].append(
                    " ".join("".join(self.option_text).split())
                )
            self.in_option = False
            self.option_text = []

    def finish(self):
        for control in self.controls:
            if control["id"] in self.labels and self.labels[control["id"]]:
                control["unsafe_text_context"] = True
        return self.form_count, self.controls


class _FixtureLocator:
    def __init__(self, page, selector, *, count, controls=None):
        self._page = page
        self._selector = selector
        self._count = count
        self._controls = controls

    @property
    def first(self):
        return self

    def count(self):
        self._page.reads.append(("count", self._selector))
        return self._count

    def evaluate(self, script, *args, **kwargs):
        if self._controls is None:
            raise AssertionError("adapter evaluated a non-form locator")
        self._page.reads.append(("evaluate", "metadata"))
        return copy.deepcopy(self._controls)

    def _forbidden(self, *args, **kwargs):
        raise AssertionError("adapter attempted a mutating browser action")

    fill = click = check = set_input_files = select_option = press = _forbidden


class _FixturePage:
    """Deterministic DOM facade derived from one fixture HTML file."""

    def __init__(self, markup, *, url=_ROUTE):
        parser = _FixtureDomParser()
        parser.feed(markup)
        parser.close()
        self.form_count, self.controls = parser.finish()
        self.markup = markup
        self.url = url
        self.reads = []

    def _challenge_present(self, selector):
        lowered_markup = self.markup.casefold()
        lowered_selector = selector.casefold()
        return any(
            marker in lowered_selector and marker in lowered_markup
            for marker in _CHALLENGE_MARKERS
        )

    def locator(self, selector):
        if selector == "form":
            return _FixtureLocator(
                self, selector, count=self.form_count, controls=self.controls,
            )
        return _FixtureLocator(
            self, selector, count=1 if self._challenge_present(selector) else 0,
        )


class _ZeroCountLocator:
    @property
    def first(self):
        return self

    def count(self):
        return 0


def _project_dom_report(report):
    return {
        "status": report["status"],
        "reason": report["reason"],
        "fields": [
            {
                "id": field.get("id"),
                "name": field.get("name"),
                "type": field.get("input_type") or field.get("tag"),
                "semantic_field_id": field.get("semantic_field_id"),
                "sensitivity": field.get("sensitivity"),
                "ambiguous": field.get("ambiguous"),
            }
            for field in report["fields"]
        ],
    }


def _control(name, input_type="text", *, tag="input", aria_label=None):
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
        "sensitivity": "STANDARD",
        "ambiguous": False,
    }


class SmartRecruitersApplicationAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = SmartRecruitersApplicationAdapter()

    def test_normalizes_canonical_smartrecruiters_job_route(self):
        normalized = self.adapter.normalize_route({
            "provider": "smartrecruiters",
            "url": "https://jobs.smartrecruiters.com/Example/743999123456789-Software-Engineer?source=fixture",
        })

        self.assertEqual(normalized, {
            "provider": "smartrecruiters",
            "tenant": "example",
            "requisition": "743999123456789",
            "url": "https://jobs.smartrecruiters.com/example/743999123456789-Software-Engineer",
        })

    def test_rejects_untrusted_hosts_and_non_job_route_shapes(self):
        invalid = (
            {"provider": "lever", "url": "https://jobs.smartrecruiters.com/example/743999123456789"},
            {"provider": "smartrecruiters", "url": "http://jobs.smartrecruiters.com/example/743999123456789"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com.attacker.test/example/743999123456789"},
            {"provider": "smartrecruiters", "url": "https://user@jobs.smartrecruiters.com/example/743999123456789"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com:444/example/743999123456789"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/job/743999123456789"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/not-a-job-id"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/743999123456789/extra"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/743999123456789#apply"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/743999123456789-role/"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/1234567-role"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/123456789012345678901"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/743999123456789-" + "a" * 161},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/743999123456789-role\\extra"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com\\attacker/example/743999123456789"},
            {"provider": "smartrecruiters", "url": " https://jobs.smartrecruiters.com/example/743999123456789"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/743999123456789\n"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiter\u017f.com/example/743999123456789"},
            {"provider": "smartrecruiter\u017f", "url": "https://jobs.smartrecruiters.com/example/743999123456789"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/exa\u017fple/743999123456789"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/example/743999123456789-" + "a" * 10 + "\u017f"},
            {"provider": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/" + "t" * 81 + "/743999123456789"},
            {"provider": "smartrecruiters", "url": "x" * 2049},
            {"provider": "smartrecruiters", "url": ""},
            {"provider": "smartrecruiters", "url": None},
            "not-a-mapping",
        )

        first, second, browser = _offline_sentinels()
        with first, second, browser:
            for route in invalid:
                with self.subTest(route=route):
                    self.assertIsNone(self.adapter.normalize_route(route))

    def test_normalizes_case_and_port_variants_idempotently(self):
        route = {
            "provider": "SMARTRECRUITERS",
            "url": "https://JOBS.SMARTRECRUITERS.COM:443/Example/743999123456789-role?utm_source=fixture",
            "tenant": "EXAMPLE",
            "requisition": "743999123456789",
        }
        normalized = self.adapter.normalize_route(route)
        self.assertEqual(normalized, {
            "provider": "smartrecruiters",
            "tenant": "example",
            "requisition": "743999123456789",
            "url": "https://jobs.smartrecruiters.com/example/743999123456789-role",
        })
        self.assertEqual(self.adapter.normalize_route(normalized), normalized)

        minimum = self.adapter.normalize_route({
            "provider": "smartrecruiters",
            "url": "https://jobs.smartrecruiters.com/example/12345678?source=fixture",
        })
        self.assertEqual(minimum["requisition"], "12345678")
        maximum = self.adapter.normalize_route({
            "provider": "smartrecruiters",
            "url": "https://jobs.smartrecruiters.com/example/12345678901234567890",
        })
        self.assertEqual(maximum["requisition"], "12345678901234567890")

    def test_rejects_route_metadata_that_conflicts_with_url(self):
        url = "https://jobs.smartrecruiters.com/example/743999123456789-role"
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "smartrecruiters", "url": url, "tenant": "other",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "smartrecruiters", "url": url, "requisition": "743999123456788",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "smartrecruiters", "url": url, "tenant": "exa\u017fple",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "smartrecruiters", "url": url, "tenant": 123,
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "smartrecruiters", "url": url, "requisition": 743999123456789,
        }))

    def test_declares_only_review_metadata_and_owned_fixture_capabilities(self):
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

    def test_declares_only_review_and_metadata_capabilities(self):
        self.assertEqual(self.adapter.capabilities(), _EXPECTED_CAPABILITIES)

    def test_capability_declaration_matches_registered_surface_and_absent_actions(self):
        declared = self.adapter.capabilities()
        self.assertIsInstance(declared, dict)
        self.assertTrue(all(type(value) is bool for value in declared.values()))
        self.assertEqual(declared, _EXPECTED_CAPABILITIES)
        self.assertEqual(self.adapter.provider, "smartrecruiters")
        registered = get_provider("smartrecruiters")
        self.assertIsInstance(registered, SmartRecruitersApplicationAdapter)
        self.assertEqual(capabilities("smartrecruiters"), declared)
        self.assertEqual(
            normalize_route("smartrecruiters", {"provider": "smartrecruiters", "url": _ROUTE}),
            self.adapter.normalize_route({"provider": "smartrecruiters", "url": _ROUTE}),
        )
        for method in ("capabilities", "normalize_route", "analyze_page", "requires_human_review"):
            self.assertTrue(callable(getattr(self.adapter, method, None)), method)
        for method in _ABSENT_ACTIONS:
            self.assertFalse(callable(getattr(self.adapter, method, None)), method)

    def test_deterministic_fixtures_produce_repeatable_value_free_contract_reports(self):
        self.assertTrue(_FIXTURE_DIR.is_dir())
        expected_fixtures = _EXPECTED["fixtures"]
        self.assertEqual(
            {path.name for path in _FIXTURE_DIR.glob("*.html")},
            set(expected_fixtures),
        )
        first, second, browser = _offline_sentinels()
        with first, second, browser:
            for name, expected in expected_fixtures.items():
                with self.subTest(fixture=name):
                    markup = (_FIXTURE_DIR / name).read_text(encoding="utf-8")
                    page = _FixturePage(markup)
                    report = self.adapter.analyze_page(page)
                    repeat = self.adapter.analyze_page(_FixturePage(markup))

                    self.assertEqual(_project_dom_report(report), {
                        "status": expected["status"],
                        "reason": expected["reason"],
                        "fields": expected["fields"],
                    })
                    self.assertEqual(report, repeat)
                    self.assertIs(
                        self.adapter.requires_human_review(report),
                        expected["requires_human_review"],
                    )
                    self.assertTrue(all(
                        mode in {"count", "evaluate"} for mode, _ in page.reads
                    ))
                    serialized = json.dumps(report, sort_keys=True)
                    for marker in _PRIVATE_MARKERS:
                        self.assertNotIn(marker, serialized)
                    self.assertNotIn('"value":', serialized)
                    for field in report["fields"]:
                        self.assertNotIn("value", field)
                        self.assertNotIn("current_value", field)
                        self.assertNotIn("answer", field)

                    static = analyze_application_form(
                        "smartrecruiters", markup, route_url=_ROUTE,
                    )
                    self.assertEqual(static, _EXPECTED["static_report"])
                    self.assertEqual(
                        analyze_application_form(
                            "smartrecruiters", markup, route_url=_ROUTE,
                        ),
                        static,
                    )
                    static_serialized = json.dumps(static, sort_keys=True)
                    for marker in _PRIVATE_MARKERS:
                        self.assertNotIn(marker, static_serialized)
                    self.assertNotIn("submission", static_serialized)
                    self.assertNotIn("confirmation", static_serialized)

    def test_static_boundary_always_requires_bounded_dom_inspection(self):
        first, second, browser = _offline_sentinels()
        with first, second, browser:
            for path in sorted(_FIXTURE_DIR.glob("*.html")):
                with self.subTest(fixture=path.name):
                    report = analyze_application_form(
                        "smartrecruiters",
                        path.read_text(encoding="utf-8"),
                        route_url=_ROUTE,
                    )
                    self.assertEqual(report, _EXPECTED["static_report"])
                    self.assertTrue(self.adapter.requires_human_review(report))
                    self.assertNotIn("PRIVATE_", json.dumps(report))

    def test_unknown_sensitive_and_challenge_protected_forms_require_review(self):
        self.assertTrue(self.adapter.requires_human_review({"status": "UNKNOWN", "fields": []}))
        self.assertTrue(self.adapter.requires_human_review(None))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": []}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            {"sensitivity": "SENSITIVE", "ambiguous": False},
        ]}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            {"sensitivity": "STANDARD", "ambiguous": True},
        ]}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("custom_q", tag="textarea", aria_label="Why do you want to work here?"),
        ]}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("custom_q", aria_label="Why do you want to work here?"),
        ]}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("resume", "file", aria_label="Resume"),
        ]}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("account_password", "password", aria_label="Password"),
        ]}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("email", aria_label="Why do you want to work here?"),
        ]}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            {"sensitivity": "STANDARD", "ambiguous": False},
        ]}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("\u017f", aria_label="Full name"),
        ]}))
        self.assertFalse(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("full_name", aria_label="Full name"),
        ]}))
        self.assertFalse(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("email", "email", aria_label="Email address"),
            _control("phone", "tel", aria_label="Phone number"),
            _control("country", tag="select", aria_label="Country"),
        ]}))
        self.assertFalse(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("internal_field_1", aria_label="Email address"),
        ]}))
        self.assertTrue(self.adapter.requires_human_review({"status": "PASS", "fields": [
            _control("email", "email", aria_label="Email address"),
            _control("custom_q", aria_label="Why do you want to work here?"),
        ]}))

    def test_nonempty_aria_label_is_authoritative_for_unknown_prompt_review(self):
        class SyntheticPage:
            url = _ROUTE

            def locator(self, selector):
                if selector == "form":
                    class FormLocator:
                        @property
                        def first(inner_self):
                            return inner_self

                        def count(inner_self):
                            return 1

                        def evaluate(inner_self, script, *args, **kwargs):
                            control = _control(
                                "email",
                                aria_label="Why do you want to work here?",
                            )
                            control.pop("sensitivity")
                            control.pop("ambiguous")
                            return [control]

                    return FormLocator()
                return _ZeroCountLocator()

        analysis = self.adapter.analyze_page(SyntheticPage())
        self.assertEqual(analysis["status"], "PASS")
        self.assertIsNone(analysis["reason"])
        self.assertEqual(analysis["fields"][0]["name"], "email")
        self.assertEqual(analysis["fields"][0]["aria_label"],
                         "Why do you want to work here?")
        self.assertEqual(analysis["fields"][0]["sensitivity"], "STANDARD")
        self.assertIs(analysis["fields"][0]["ambiguous"], False)
        self.assertTrue(self.adapter.requires_human_review(analysis))

    def test_untrusted_form_origins_stop_before_challenge_or_form_inspection(self):
        class UntrustedPage:
            def __init__(self, url):
                self.url = url
                self.reads = []

            def locator(self, selector):
                self.reads.append(selector)
                raise AssertionError("untrusted origin must not be inspected")

        invalid_urls = (
            "http://jobs.smartrecruiters.com/example/743999123456789-role",
            "https://jobs.smartrecruiters.com.attacker.test/example/743999123456789-role",
            "https://attacker.test/jobs.smartrecruiters.com/example/743999123456789-role",
            "https://user@jobs.smartrecruiters.com/example/743999123456789-role",
            "https://jobs.smartrecruiters.com:444/example/743999123456789-role",
            "https://jobs.smartrecruiters.com./example/743999123456789-role",
            "https://jobs.smartrecruiter\u017f.com/example/743999123456789-role",
            "https://jobs.smartrecruiters.com/exa\u017fple/743999123456789-role",
            "not-a-url",
            "",
            None,
            123,
        )
        with patch(
            "services.applications.adapters.smartrecruiters.analyze_form_page",
            side_effect=AssertionError("form analysis must not run"),
        ):
            for url in invalid_urls:
                with self.subTest(url=url):
                    page = UntrustedPage(url)
                    self.assertEqual(self.adapter.analyze_page(page), {
                        "status": "UNKNOWN",
                        "reason": "UNTRUSTED_FORM_ORIGIN",
                        "fields": [],
                    })
                    self.assertEqual(page.reads, [])
        with patch(
            "services.applications.adapters.smartrecruiters.analyze_form_page",
            return_value={"status": "PASS", "reason": None, "fields": []},
        ):
            markup = (_FIXTURE_DIR / "standard_contact.html").read_text(encoding="utf-8")
            page = _FixturePage(
                markup,
                url="https://jobs.smartrecruiters.com:443/example/743999123456789-role",
            )
            self.assertEqual(self.adapter.analyze_page(page)["status"], "PASS")

    def test_challenge_markers_block_form_inspection_for_known_widget_families(self):
        first, second, browser = _offline_sentinels()
        markup_by_marker = {
            "captcha": '<iframe src="https://captcha.example/widget"></iframe>',
            "challenges.cloudflare.com": (
                '<iframe src="https://challenges.cloudflare.com/turnstile/v0/api.js">'
                "</iframe>"
            ),
            "turnstile": '<div class="turnstile-widget"></div>',
            "arkoselabs.com": '<iframe src="https://arkoselabs.com/fc/widget"></iframe>',
            "funcaptcha": '<iframe src="https://cdn.funcaptcha.com/widget"></iframe>',
            "hcaptcha": '<div class="h-captcha" id="hcaptcha-box"></div>',
            "datadome": '<div data-datadome="true"></div>',
            "geetest": '<div id="geetest-box"></div>',
            "cf-chl": '<div id="cf-chl-widget"></div>',
            "data-sitekey": (
                '<div data-sitekey="PRIVATE_SITEKEY_MJ_REQ_122_A04"></div>'
            ),
        }
        self.assertEqual(set(markup_by_marker), set(_CHALLENGE_MARKERS))
        with first, second, browser, patch(
            "services.applications.adapters.smartrecruiters.analyze_form_page",
            side_effect=AssertionError("challenge page form must not be inspected"),
        ):
            for marker, snippet in markup_by_marker.items():
                with self.subTest(marker=marker):
                    page = _FixturePage(
                        f"<form><input id='email' name='email' type='email'>"
                        f"{snippet}</form>"
                    )
                    report = self.adapter.analyze_page(page)
                    self.assertEqual(report, {
                        "status": "UNKNOWN",
                        "reason": "CHALLENGE_PROTECTED_FORM",
                        "fields": [],
                    })
                    self.assertTrue(self.adapter.requires_human_review(report))
                    self.assertEqual(len(page.reads), 1)
                    self.assertEqual(page.reads[0][0], "count")
                    self.assertNotIn("PRIVATE_SITEKEY", json.dumps(report))

    def test_challenge_check_and_form_failures_preserve_control_or_fail_closed(self):
        class FailingLocator:
            def __init__(self, error):
                self._error = error
                self.first = self

            def count(self):
                raise self._error

            def evaluate(self, script, *args, **kwargs):
                raise self._error

        class FailingPage:
            url = _ROUTE

            def __init__(self, error):
                self._error = error

            def locator(self, selector):
                return FailingLocator(self._error)

        with patch(
            "services.applications.adapters.smartrecruiters.analyze_form_page",
            side_effect=AssertionError("challenge failure must stop before form analysis"),
        ):
            for error_type in (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
                with self.subTest(error_type=error_type.__name__):
                    error = error_type()
                    with self.assertRaises(error_type) as caught:
                        self.adapter.analyze_page(FailingPage(error))
                    self.assertIs(caught.exception, error)

            fallback = self.adapter.analyze_page(FailingPage(RuntimeError("PRIVATE_DOM_ERR")))
            self.assertEqual(fallback, {
                "status": "UNKNOWN",
                "reason": "CHALLENGE_CHECK_UNAVAILABLE",
                "fields": [],
            })
            self.assertNotIn("PRIVATE_DOM_ERR", json.dumps(fallback))

        class MetadataFailingPage:
            url = _ROUTE

            def __init__(self, error):
                self._error = error

            def locator(self, selector):
                if selector == "form":
                    page_error = self._error

                    class FormLocator:
                        @property
                        def first(inner_self):
                            return inner_self

                        def count(inner_self):
                            return 1

                        def evaluate(inner_self, script, *args, **kwargs):
                            raise page_error

                    return FormLocator()
                return _ZeroCountLocator()

        for error_type in (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            with self.subTest(metadata_error=error_type.__name__):
                error = error_type()
                with self.assertRaises(error_type) as caught:
                    self.adapter.analyze_page(MetadataFailingPage(error))
                self.assertIs(caught.exception, error)

        ordinary = self.adapter.analyze_page(
            MetadataFailingPage(RuntimeError("PRIVATE_METADATA_ERR"))
        )
        self.assertEqual(ordinary, {
            "status": "UNKNOWN",
            "reason": "DOM_ANALYSIS_FAILED",
            "fields": [],
        })
        self.assertNotIn("PRIVATE_METADATA_ERR", json.dumps(ordinary))

    def test_check_callback_cancels_before_page_access_or_form_inspection(self):
        class PoisonPage:
            def __getattribute__(self, name):
                raise AssertionError("cancelled check must not touch the page")

        cancelled = OperationCancelled("controlled cancellation")
        calls = []

        def check():
            calls.append("check")
            raise cancelled

        with self.assertRaises(OperationCancelled) as caught:
            self.adapter.analyze_page(PoisonPage(), check=check)
        self.assertIs(caught.exception, cancelled)
        self.assertEqual(calls, ["check"])

        calls.clear()
        markup = (_FIXTURE_DIR / "standard_contact.html").read_text(encoding="utf-8")
        page = _FixturePage(markup)

        def budget_check():
            calls.append("check")
            if len(calls) == 3:
                raise OperationCancelled("deadline reached")

        with self.assertRaises(OperationCancelled):
            self.adapter.analyze_page(page, check=budget_check)
        self.assertGreaterEqual(len(calls), 3)
        self.assertTrue(all(mode in {"count", "evaluate"} for mode, _ in page.reads))

    def test_forbidden_value_metadata_is_rejected_without_echoing_values(self):
        class Page:
            url = _ROUTE

            def locator(self, selector):
                if selector == "form":
                    class FormLocator:
                        @property
                        def first(inner_self):
                            return inner_self

                        def count(inner_self):
                            return 1

                        def evaluate(inner_self, script, *args, **kwargs):
                            return [{
                                "tag": "input",
                                "name": "email",
                                "id": "email",
                                "input_type": "email",
                                "value": "PRIVATE_EMAIL_MJ_REQ_122_A04",
                            }]

                    return FormLocator()

                class ChallengeLocator:
                    @property
                    def first(inner_self):
                        return inner_self

                    def count(inner_self):
                        return 0

                return ChallengeLocator()

        report = self.adapter.analyze_page(Page())
        self.assertEqual(report, {
            "status": "UNKNOWN",
            "reason": "FORBIDDEN_VALUE_METADATA",
            "fields": [],
        })
        self.assertTrue(self.adapter.requires_human_review(report))
        self.assertNotIn("PRIVATE_EMAIL_MJ_REQ_122_A04", json.dumps(report))

    def test_datadome_marker_blocks_an_otherwise_standard_email_form(self):
        class Form:
            def evaluate(self, script, **kwargs):
                return [{"tag": "input", "name": "email", "input_type": "email"}]

        class FormCollection:
            first = Form()

            def count(self):
                return 1

        class Locator:
            def __init__(self, count):
                self._count = count

            def count(self):
                return self._count

        class Page:
            url = "https://jobs.smartrecruiters.com/example/743999123456789-role"

            def locator(self, selector):
                if selector == "form":
                    return FormCollection()
                return Locator(1 if "[data-datadome]" in selector else 0)

        page = Page()
        result = self.adapter.analyze_page(page)

        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "CHALLENGE_PROTECTED_FORM")
        self.assertTrue(self.adapter.requires_human_review(result))

    @patch("services.applications.adapters.smartrecruiters.analyze_form_page")
    def test_analyzes_only_allowlisted_origin_and_detects_challenge_markers(self, analyze):
        class Locator:
            def __init__(self, count):
                self._count = count
            def count(self):
                return self._count

        class Page:
            url = "https://jobs.smartrecruiters.com/example/743999123456789-role"
            challenge_count = 0
            def locator(self, selector):
                return Locator(self.challenge_count if "captcha" in selector else 0)

        page = Page()
        analyze.return_value = {"status": "PASS", "reason": None, "fields": [
            {"sensitivity": "STANDARD", "ambiguous": False},
        ]}
        self.assertEqual(self.adapter.analyze_page(page)["status"], "PASS")
        analyze.assert_called_once_with(page)

        page.challenge_count = 1
        self.assertEqual(self.adapter.analyze_page(page), {
            "status": "UNKNOWN", "reason": "CHALLENGE_PROTECTED_FORM", "fields": [],
        })
        analyze.reset_mock()

        page.challenge_count = 0
        page.url = "https://attacker.test/example/743999123456789-role"
        self.assertEqual(self.adapter.analyze_page(page), {
            "status": "UNKNOWN", "reason": "UNTRUSTED_FORM_ORIGIN", "fields": [],
        })
        analyze.assert_not_called()


if __name__ == "__main__":
    unittest.main()
