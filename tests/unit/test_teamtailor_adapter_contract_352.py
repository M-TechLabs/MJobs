"""Teamtailor adapter acceptance contract for MJ-REQ-122.A07 / issue #352.

Every fixture and page object here is synthetic and in-process. These tests
never launch a browser, fetch a page, fill a control, select a document,
submit an application, or claim confirmation.
"""
from __future__ import annotations

from html.parser import HTMLParser
import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.teamtailor import TeamtailorApplicationAdapter
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)
from services.applications.provider_registry import (
    capabilities,
    get_provider,
    normalize_route,
    providers,
)
from services.ats_detection.detector import detect_ats


CANONICAL_ROUTE = "https://acme.teamtailor.com/jobs/senior-engineer"
CANONICAL_NORMALIZED = {
    "provider": "teamtailor",
    "tenant": "acme",
    "requisition": "senior-engineer",
    "url": CANONICAL_ROUTE,
}
FIXTURE_DIR = (
    Path(__file__).resolve().parents[1]
    / "fixtures" / "adapter_352" / "teamtailor"
)
EXPECTED = json.loads(
    (FIXTURE_DIR / "expected_reports.json").read_text(encoding="utf-8")
)
PRIVATE_MARKERS = (
    "PRIVATE_DECOY_NAME_352",
    "private-decoy-352@example.invalid",
    "PRIVATE_DECOY_ANSWER_352",
    "PRIVATE_DECOY_HIDDEN_352",
    "PRIVATE_DECOY_PASSWORD_352",
    "+10000000352",
)


def _normalize(value):
    if value is None:
        return None
    result = " ".join(str(value).split())
    return result or None


def _offline_sentinels():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class _TeamtailorFixtureParser(HTMLParser):
    """Derive value-free DOM metadata from a synthetic Teamtailor fixture."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.form_count = 0
        self.controls = []
        self.source_attrs = []
        self._label_texts = []
        self._in_label = False
        self._label_chunks = None
        self._select = None
        self._option_chunks = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            self.form_count += 1
        elif tag == "label":
            self._in_label = True
            self._label_chunks = []
        elif tag in {"input", "select", "textarea"}:
            control = {
                "tag": tag,
                "labels": [],
                "name": attributes.get("name"),
                "id": attributes.get("id"),
                "placeholder": attributes.get("placeholder"),
                "aria_label": attributes.get("aria-label"),
                "input_type": (
                    (attributes.get("type") or "text") if tag == "input" else None
                ),
                "nearby_text": None,
                "section_heading": None,
                "fieldset_legend": None,
                "unsafe_text_context": False,
                "options": [],
            }
            self.controls.append(control)
            self.source_attrs.append(attributes)
            if tag == "select":
                self._select = control
        elif tag == "option" and self._select is not None:
            self._option_chunks = []

    def handle_data(self, data):
        if self._in_label and self._label_chunks is not None:
            self._label_chunks.append(data)
        if self._option_chunks is not None:
            self._option_chunks.append(data)

    def handle_endtag(self, tag):
        if tag == "label" and self._in_label:
            label = " ".join("".join(self._label_chunks).split())
            if label:
                self._label_texts.append(label)
            self._in_label = False
            self._label_chunks = None
        elif tag == "option" and self._select is not None and self._option_chunks is not None:
            label = " ".join("".join(self._option_chunks).split())
            if label:
                self._select["options"].append(label)
            self._option_chunks = None
        elif tag == "select":
            self._select = None

    def finish(self):
        if self._label_texts:
            for control in self.controls:
                control["unsafe_text_context"] = True


class _FixtureLocator:
    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    @property
    def first(self):
        return self

    def locator(self, selector):
        return _FixtureLocator(self._page, selector)

    def count(self):
        if self._selector == "form":
            return self._page.form_count
        if self._selector == "input, select, textarea":
            return len(self._page.controls)
        self._page.challenge_checks += 1
        return 1 if self._page.matches_challenge(self._selector) else 0

    def evaluate(self, script, arg=None, *, timeout=None):
        if "unsafe_text_context" in script:
            self._page.metadata_evaluations += 1
            return [dict(control) for control in self._page.controls]
        if "paint_styles" in script:
            self._page.state_evaluations += 1
            return self._page.control_states()
        raise AssertionError("unexpected browser script")


class _FixturePage:
    """In-process synthetic page surface with no browser actions."""

    def __init__(self, fixture_name, *, state_overrides=None):
        html = (FIXTURE_DIR / f"{fixture_name}.html").read_text(encoding="utf-8")
        parser = _TeamtailorFixtureParser()
        parser.feed(html)
        parser.finish()
        self.html = html
        self.form_count = parser.form_count
        self.controls = parser.controls
        self.source_attrs = parser.source_attrs
        self.state_overrides = state_overrides or {}
        self.metadata_evaluations = 0
        self.state_evaluations = 0
        self.challenge_checks = 0

    def locator(self, selector):
        return _FixtureLocator(self, selector)

    def matches_challenge(self, selector):
        lowered_html = self.html.lower()
        lowered_selector = selector.lower()
        tokens = [
            token for token in ("captcha", "turnstile", "challenge", "cf-chl")
            if token in lowered_selector
        ]
        if any(token in lowered_html for token in tokens):
            return True
        if "data-sitekey" in lowered_selector and "data-sitekey" in lowered_html:
            return True
        return "data-cf-chl" in lowered_selector and "data-cf-chl" in lowered_html

    def control_states(self):
        states = []
        for index, (control, attributes) in enumerate(
                zip(self.controls, self.source_attrs)):
            style = (attributes.get("style") or "").lower().replace(" ", "")
            visible = (
                "display:none" not in style
                and "visibility:hidden" not in style
                and "opacity:0" not in style
                and "hidden" not in attributes
                and attributes.get("aria-hidden") != "true"
            )
            disabled = ("disabled" in attributes
                        or attributes.get("aria-disabled") == "true")
            readonly = ("readonly" in attributes
                        or attributes.get("aria-readonly") == "true")
            tag = control["tag"]
            input_type = control["input_type"]
            if isinstance(input_type, str):
                input_type = input_type.casefold()
            state = {
                "tag": tag,
                "input_type": input_type,
                "name": _normalize(attributes.get("name")),
                "id": _normalize(attributes.get("id")),
                "user_visible": visible,
                "user_editable": (
                    visible and tag in {"input", "select", "textarea"}
                    and not disabled and not readonly and input_type != "hidden"
                ),
                "paint_styles": [{
                    "clip_path": "none", "clip": "auto", "contain": "none",
                }],
                "control_rect": {
                    "left": 10, "top": 10, "right": 20, "bottom": 20,
                },
                "overflow_clip_regions": [],
                "clip_geometry_transformed": False,
            }
            state.update(self.state_overrides.get(index, {}))
            states.append(state)
        return states


def _summary(analysis, adapter):
    return {
        "status": analysis.get("status"),
        "reason": analysis.get("reason"),
        "requires_human_review": adapter.requires_human_review(analysis),
        "fields": [
            {
                "name": field.get("name"),
                "tag": field.get("tag"),
                "input_type": field.get("input_type"),
                "sensitivity": field.get("sensitivity"),
                "user_visible": field.get("user_visible"),
                "user_editable": field.get("user_editable"),
            }
            for field in analysis.get("fields", [])
        ],
    }


class TeamtailorAdapterContract352Tests(unittest.TestCase):
    def setUp(self):
        self.adapter = TeamtailorApplicationAdapter()

    def test_capabilities_declare_exact_review_only_boundary(self):
        self.assertEqual(self.adapter.provider, "teamtailor")
        declared = self.adapter.capabilities()
        self.assertEqual(declared, {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_upload": False,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        })
        self.assertTrue(all(type(value) is bool for value in declared.values()))
        self.assertIs(declared.get("autofill", False), False)
        self.assertIs(declared.get("confirmation", False), False)
        for name in (
            "fill", "click", "goto", "press_key", "set_input_files",
            "submit", "submit_application", "confirm", "validate_page",
            "upload_mock_fixture_documents",
        ):
            self.assertFalse(callable(getattr(self.adapter, name, None)), name)

    def test_registry_wires_teamtailor_detection_but_not_application_support(self):
        self.assertIn("teamtailor", providers())
        adapter = get_provider("teamtailor")
        self.assertIsInstance(adapter, TeamtailorApplicationAdapter)
        self.assertEqual(capabilities("teamtailor"), adapter.capabilities())
        detected = detect_ats(CANONICAL_ROUTE)
        self.assertEqual(detected.status, "MATCH")
        self.assertEqual(detected.provider, "teamtailor")
        self.assertEqual(detected.evidence, ("HOSTNAME",))
        self.assertFalse(detected.application_supported)

    def test_route_normalization_canonicalizes_only_tenant_teamtailor_job_routes(self):
        self.assertEqual(normalize_route("teamtailor", {
            "provider": "TEAMTAILOR",
            "url": "https://ACME.Teamtailor.com/jobs/Senior-Engineer?source=fixture",
        }), CANONICAL_NORMALIZED)
        self.assertEqual(normalize_application_route(
            "Teamtailor",
            "https://Acme.teamtailor.com/jobs/Senior-Engineer/?utm_source=fixture",
        ), None)
        self.assertEqual(normalize_application_route(
            "teamtailor",
            "https://Acme.teamtailor.com/jobs/Senior-Engineer?utm_source=fixture",
            route_metadata={"tenant": "Acme", "requisition": "Senior-Engineer"},
        ), CANONICAL_NORMALIZED)

        invalid_routes = (
            {"provider": "greenhouse", "url": CANONICAL_ROUTE},
            {"provider": "teamtailor", "url": "http://acme.teamtailor.com/jobs/senior-engineer"},
            {"provider": "teamtailor", "url": "https://acme.teamtailor.com.attacker.test/jobs/senior-engineer"},
            {"provider": "teamtailor", "url": "https://user@acme.teamtailor.com/jobs/senior-engineer"},
            {"provider": "teamtailor", "url": "https://acme.teamtailor.com:443/jobs/senior-engineer"},
            {"provider": "teamtailor", "url": "https://acme.teamtailor.com/jobs/senior-engineer#apply"},
            {"provider": "teamtailor", "url": "https://acme.teamtailor.com/jobs/%2fadmin"},
            {"provider": "teamtailor", "url": "https://acme.teamtailor.com/jobs/senior-engineer/apply"},
            {"provider": "teamtailor", "url": "https://acme.teamtailor.com/jobs/senior-engineer/"},
            {"provider": "teamtailor", "url": "https://teamtailor.com/jobs/senior-engineer"},
            {"provider": "teamtailor", "url": " https://acme.teamtailor.com/jobs/senior-engineer"},
            {"provider": "teamtailor", "url": "https://acme.teamtailor.com/jobs/senior-engineer\n"},
            {"provider": "teamtailor", "url": "https://\u212acme.teamtailor.com/jobs/senior-engineer"},
            {"provider": "teamtailor", "url": "https://acmesoft.teamtailor.com/jobs/role\u017f"},
            {
                "provider": "teamtailor",
                "url": CANONICAL_ROUTE,
                "tenant": "other",
            },
            {
                "provider": "teamtailor",
                "url": CANONICAL_ROUTE,
                "tenant": "acme\u017f",
            },
            {
                "provider": "teamtailor",
                "url": CANONICAL_ROUTE,
                "requisition": "other",
            },
            {
                "provider": "teamtailor",
                "url": CANONICAL_ROUTE,
                "requisition": "senior-engineer\u017f",
            },
        )
        for route in invalid_routes:
            with self.subTest(route=route):
                self.assertIsNone(normalize_route("teamtailor", route))

    def test_static_fixture_analysis_is_deterministic_and_requires_dom_inspection(self):
        fixture_paths = sorted(FIXTURE_DIR.glob("*.html"))
        self.assertEqual(
            {path.stem for path in fixture_paths},
            set(EXPECTED),
        )
        expected = {
            "status": "REVIEW_REQUIRED",
            "reason": "DOM_INSPECTION_REQUIRED",
            "fields": [],
        }
        first_socket, second_socket, browser = _offline_sentinels()
        with first_socket, second_socket, browser:
            for path in fixture_paths:
                with self.subTest(fixture=path.stem):
                    first = analyze_application_form(
                        "teamtailor", path.read_bytes(), route_url=CANONICAL_ROUTE,
                    )
                    second = analyze_application_form(
                        "teamtailor", path.read_bytes(), route_url=CANONICAL_ROUTE,
                    )
                    off_host = analyze_application_form(
                        "teamtailor", path.read_bytes(),
                        route_url="https://acme.teamtailor.com.attacker.test/jobs/senior-engineer",
                    )
                    self.assertEqual(first, expected)
                    self.assertEqual(first, second)
                    self.assertEqual(off_host, {
                        "status": "REVIEW_REQUIRED",
                        "reason": "ROUTE_UNSUPPORTED",
                        "fields": [],
                    })
                    serialized = json.dumps(first, sort_keys=True)
                    for marker in PRIVATE_MARKERS:
                        self.assertNotIn(marker, serialized)

    def test_analyze_page_fixtures_match_golden_reports_and_leak_no_values(self):
        self.assertEqual(
            {path.stem for path in FIXTURE_DIR.glob("*.html")},
            set(EXPECTED),
        )
        for fixture_name, golden in EXPECTED.items():
            with self.subTest(fixture=fixture_name):
                page = _FixturePage(fixture_name)
                first = self.adapter.analyze_page(page)
                second = self.adapter.analyze_page(page)
                self.assertEqual(first, second)
                self.assertEqual(_summary(first, self.adapter), golden)
                serialized = json.dumps(first, sort_keys=True)
                for marker in PRIVATE_MARKERS:
                    self.assertNotIn(marker, serialized)
                self.assertNotIn("submission", serialized)
                self.assertNotIn("confirmation", serialized)
                for field in first.get("fields", []):
                    self.assertNotIn("value", field)
                    self.assertIs(type(field["user_visible"]), bool)
                    self.assertIs(type(field["user_editable"]), bool)
                if fixture_name.startswith("challenge_"):
                    self.assertEqual(first, {
                        "status": "UNKNOWN",
                        "reason": "CHALLENGE_PROTECTED",
                        "fields": [],
                    })
                    self.assertEqual(page.metadata_evaluations, 0)
                    self.assertEqual(page.state_evaluations, 0)
                    self.assertGreater(page.challenge_checks, 0)

    def test_control_identity_change_after_metadata_fails_closed(self):
        cases = (
            {"name": "custom_question", "id": "custom_question", "input_type": "text"},
            {"name": "email", "id": "better_email", "input_type": "email"},
            {"name": "email", "id": "email", "input_type": "url"},
            {"name": "email", "id": "email", "tag": "textarea", "input_type": None},
        )
        for override in cases:
            with self.subTest(override=override):
                page = _FixturePage("standard_contact", state_overrides={1: override})
                analysis = self.adapter.analyze_page(page)
                self.assertEqual(analysis, {
                    "status": "UNKNOWN",
                    "reason": "FORM_CONTROL_METADATA_CHANGED",
                    "fields": [],
                })
                self.assertTrue(self.adapter.requires_human_review(analysis))
                serialized = json.dumps(analysis, sort_keys=True)
                for marker in PRIVATE_MARKERS:
                    self.assertNotIn(marker, serialized)

    def test_requires_human_review_rejects_malformed_and_unseen_states(self):
        unsafe = (
            None,
            {"status": "UNKNOWN", "fields": []},
            {"status": "PASS", "fields": []},
            {"status": "PASS", "fields": [{
                "name": "email", "sensitivity": "STANDARD",
                "ambiguous": False, "tag": "input", "input_type": "email",
                "labels": ["Email"],
            }]},
        )
        for analysis in unsafe:
            with self.subTest(analysis=analysis):
                self.assertTrue(self.adapter.requires_human_review(analysis))


if __name__ == "__main__":
    unittest.main()
