"""Workable adapter acceptance contract for MJ-REQ-122.A05 / issue #350.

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

from services.applications.adapters.workable import WorkableApplicationAdapter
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


CANONICAL_ROUTE = "https://apply.workable.com/exampleco/j/abc123def"
CANONICAL_NORMALIZED = {
    "provider": "workable",
    "tenant": "exampleco",
    "requisition": "abc123def",
    "url": CANONICAL_ROUTE,
}
FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "workable_application_form.html"
)
FIXTURE_HTML = FIXTURE_PATH.read_text(encoding="utf-8")
FIXTURE_BYTES = FIXTURE_PATH.read_bytes()
PRIVATE_MARKERS = (
    "PRIVATE-DECOY-WORKABLE-NAME",
    "private-workable@example.invalid",
    "PRIVATE-DECOY-WORKABLE-ANSWER",
    "PRIVATE-DECOY-WORKABLE-GENDER",
    "+10000000000",
)
_INTERACTIVE_INPUT_TYPES = {
    "text", "email", "tel", "url", "search", "number", "date",
    "datetime-local", "time", "month", "week", "checkbox", "radio", "password",
}
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}


class _WorkableFormParser(HTMLParser):
    """Derive value-free DOM, disabled, and form-owner metadata."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.controls = []
        self.records = []
        self.forms = []
        self.id_occurrences = {}
        self._select = None
        self._option_text = None
        self._open_forms = []
        self._frames = [{
            "tag": None, "parent": None, "disabled": False, "first_legend": None,
        }]

    def _start_frame(self, tag, attributes):
        parent = self._frames[-1]
        frame = {
            "tag": tag,
            "parent": parent,
            "disabled": tag == "fieldset" and "disabled" in attributes,
            "first_legend": None,
        }
        if (tag == "legend" and parent["tag"] == "fieldset"
                and parent["first_legend"] is None):
            parent["first_legend"] = frame
        if tag not in _VOID_TAGS:
            self._frames.append(frame)

    def _end_frame(self, tag):
        if tag in _VOID_TAGS:
            return
        for index in range(len(self._frames) - 1, 0, -1):
            if self._frames[index]["tag"] == tag:
                del self._frames[index:]
                return

    def _is_disabled(self, attributes):
        if "disabled" in attributes:
            return True
        current = self._frames[-1]
        frame = current
        while frame is not None:
            if frame["tag"] == "fieldset" and frame["disabled"]:
                first_legend = frame["first_legend"]
                if first_legend is not None:
                    ancestor = current
                    while ancestor is not None and ancestor is not first_legend:
                        ancestor = ancestor["parent"]
                    if ancestor is first_legend:
                        frame = frame["parent"]
                        continue
                return True
            frame = frame["parent"]
        return False

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        attributes = {
            str(name).casefold(): value for name, value in attrs
        }
        self._start_frame(tag, attributes)
        element_id = attributes.get("id")
        if isinstance(element_id, str) and element_id:
            self.id_occurrences[element_id] = (
                self.id_occurrences.get(element_id, 0) + 1
            )
        if tag == "form":
            index = len(self.forms)
            self.forms.append({"id": attributes.get("id") or ""})
            self._open_forms.append(index)
            return
        if tag in {"input", "textarea", "select"}:
            control = {
                "tag": tag,
                "labels": [],
                "name": attributes.get("name"),
                "id": attributes.get("id"),
                "placeholder": attributes.get("placeholder"),
                "aria_label": attributes.get("aria-label"),
                "input_type": (
                    (attributes.get("type") or "text").lower() if tag == "input" else None
                ),
                "nearby_text": None,
                "section_heading": None,
                "fieldset_legend": None,
                "unsafe_text_context": False,
                "options": [],
            }
            record = {
                "control": control,
                "has_form_attr": "form" in attributes,
                "form_attr": attributes.get("form") or "",
                "inside_form": bool(self._open_forms),
                "inside_form_index": (
                    self._open_forms[0] if self._open_forms else None
                ),
                "disabled": self._is_disabled(attributes),
                "owner_form_index": None,
            }
            self.controls.append(control)
            self.records.append(record)
            if tag == "select":
                self._select = control
        elif tag == "option" and self._select is not None:
            self._option_text = []

    def handle_startendtag(self, tag, attrs):
        # HTML ignores an XML-style self-closing slash on non-void tags.
        self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self._option_text is not None:
            self._option_text.append(data)

    def handle_endtag(self, tag):
        tag = tag.casefold()
        self._end_frame(tag)
        if tag == "form" and self._open_forms:
            self._open_forms.pop()
            return
        if tag == "option" and self._select is not None and self._option_text is not None:
            label = " ".join("".join(self._option_text).split())
            if label:
                self._select["options"].append(label)
            self._option_text = None
        elif tag == "select":
            self._select = None

    def resolve_owners(self):
        forms_by_id = {}
        for index, form in enumerate(self.forms):
            form_id = form.get("id")
            if form_id and form_id not in forms_by_id:
                forms_by_id[form_id] = index
        for record in self.records:
            if record["has_form_attr"]:
                record["owner_form_index"] = (
                    forms_by_id.get(record["form_attr"])
                    if record["form_attr"] else None
                )
            else:
                record["owner_form_index"] = record["inside_form_index"]


class _ChallengeLocator:
    def __init__(self, count):
        self._count = count

    def count(self):
        return self._count


class _FormFirst:
    def __init__(self, forms, records, id_occurrences):
        self._forms = forms
        self._records = records
        self._id_occurrences = id_occurrences

    def _ownership_result(self):
        form = self._forms[0] if self._forms else {"id": ""}
        form_id = form.get("id") or ""
        ambiguous_form = bool(
            form_id and self._id_occurrences.get(form_id, 0) != 1
        )
        ambiguous_form_owner = any(
            record["has_form_attr"] and record["owner_form_index"] != 0
            for record in self._records
        )
        controls = [
            dict(record["control"]) for record in self._records
            if record["owner_form_index"] == 0 and not record["disabled"]
        ]
        return {
            "ambiguous_form": ambiguous_form,
            "ambiguous_form_owner": ambiguous_form_owner,
            "controls": controls,
        }

    def evaluate(self, script, arg=None, *, timeout=None):
        if "ambiguous_form_owner" in script:
            assert "doc.querySelectorAll('input,select,textarea')" in script
            assert "element.form === form" in script
            assert "!element.matches(':disabled')" in script
            return self._ownership_result()
        assert "form.querySelectorAll" in script
        return [
            dict(record["control"]) for record in self._records
            if record["inside_form"]
        ]


class _FormLocator:
    def __init__(self, forms, records, id_occurrences):
        self._forms = forms
        self.first = _FormFirst(forms, records, id_occurrences)

    def count(self):
        return len(self._forms)


class _ControlsLocator:
    def __init__(self, controls, state_overrides):
        self._controls = controls
        self._state_overrides = state_overrides

    def evaluate_all(self, script):
        assert "document.elementFromPoint" in script
        states = []
        for control in self._controls:
            tag = control["tag"]
            input_type = control["input_type"]
            state = {
                "tag": tag,
                "input_type": input_type,
                "name": control["name"],
                "id": control["id"],
                "visible": True,
                "editable": True,
                "interactive": (
                    tag in {"select", "textarea"}
                    or (tag == "input" and input_type in _INTERACTIVE_INPUT_TYPES)
                ),
            }
            state.update(self._state_overrides.get(control["id"], {}))
            states.append(state)
        return states


class _FixturePage:
    """In-process synthetic page surface with no browser actions."""

    def __init__(self, html, *, challenge_count=0, state_overrides=None):
        parser = _WorkableFormParser()
        parser.feed(html)
        parser.close()
        parser.resolve_owners()
        self.url = CANONICAL_ROUTE
        self._forms = parser.forms
        self._records = parser.records
        self._id_occurrences = parser.id_occurrences
        self._challenge_count = challenge_count
        self._state_overrides = state_overrides or {}
        self.control_state_calls = 0

    def locator(self, selector):
        if selector == "form":
            return _FormLocator(
                self._forms, self._records, self._id_occurrences,
            )
        if selector == "form input, form select, form textarea":
            self.control_state_calls += 1
            controls = [
                record["control"] for record in self._records
                if record["inside_form"]
            ]
            return _ControlsLocator(controls, self._state_overrides)
        if any(marker in selector for marker in (
                "captcha", "turnstile", "cf-chl", "data-sitekey")):
            return _ChallengeLocator(self._challenge_count)
        raise AssertionError(f"unexpected selector: {selector}")


class WorkableAdapterContract350Tests(unittest.TestCase):
    def setUp(self):
        self.adapter = WorkableApplicationAdapter()

    def test_capabilities_declare_exact_review_only_boundary(self):
        self.assertEqual(self.adapter.provider, "workable")
        declared = self.adapter.capabilities()
        self.assertTrue(all(type(value) is bool for value in declared.values()))
        for key in (
            "route_normalization",
            "form_metadata_extraction",
            "human_review_for_uncertainty",
        ):
            self.assertIs(declared.get(key), True, key)
        for key in ("document_upload", "live_form_interaction", "submission"):
            self.assertIs(declared.get(key), False, key)
        self.assertIs(declared.get("autofill", False), False)
        self.assertIs(declared.get("confirmation", False), False)
        # Fixture-only capabilities, when declared, must match implemented methods.
        for capability, method in (
            ("mock_fixture_upload", "upload_mock_fixture_documents"),
        ):
            implemented = callable(getattr(self.adapter, method, None))
            self.assertIs(declared.get(capability, False), implemented, capability)
        # Owned-fixture field fill and confirmation are carried by owned_fixture_actions.
        for action, method in (
            ("field_fill", "fill_mock_fixture_fields"),
            ("confirmation", "detect_mock_fixture_confirmation"),
        ):
            implemented = callable(getattr(self.adapter, method, None))
            self.assertIs(action in self.adapter.owned_fixture_actions, implemented, action)
        for name in (
            "fill", "click", "goto", "press_key", "set_input_files",
            "submit", "submit_application", "confirm",
        ):
            self.assertFalse(callable(getattr(self.adapter, name, None)), name)

    def test_registry_wires_workable_detection_but_not_application_support(self):
        self.assertIn("workable", providers())
        adapter = get_provider("workable")
        self.assertIsInstance(adapter, WorkableApplicationAdapter)
        self.assertEqual(capabilities("workable"), adapter.capabilities())
        detected = detect_ats(
            "https://careers.acme.example/jobs",
            '<script src="https://jobs.workable.com/acme/widget.js"></script>',
        )
        self.assertEqual(detected.status, "MATCH")
        self.assertEqual(detected.provider, "workable")
        self.assertEqual(detected.evidence, ("SCRIPT_URL",))
        self.assertFalse(detected.application_supported)

    def test_route_normalization_canonicalizes_only_apply_workable_routes(self):
        self.assertEqual(normalize_route("workable", {
            "provider": "workable",
            "url": "https://Apply.Workable.com/ExampleCo/j/ABC123DEF/?source=fixture",
        }), CANONICAL_NORMALIZED)
        self.assertEqual(normalize_application_route(
            "workable",
            "https://apply.workable.com/ExampleCo/j/ABC123DEF/?utm_source=fixture",
        ), CANONICAL_NORMALIZED)
        self.assertEqual(self.adapter.normalize_route({
            "provider": "workable",
            "url": "https://apply.workable.com/ExampleCo/j/ABC123DEF",
            "tenant": "ExampleCo",
            "requisition": "ABC123DEF",
        }), CANONICAL_NORMALIZED)

        invalid_routes = (
            {"provider": "lever", "url": CANONICAL_ROUTE},
            {"provider": "workable", "url": "http://apply.workable.com/exampleco/j/abc123def"},
            {"provider": "workable", "url": "https://apply.workable.com.attacker.test/exampleco/j/abc123def"},
            {"provider": "workable", "url": "https://user@apply.workable.com/exampleco/j/abc123def"},
            {"provider": "workable", "url": "https://apply.workable.com:443/exampleco/j/abc123def"},
            {"provider": "workable", "url": "https://apply.workable.com/exampleco/j/abc123def#fragment"},
            {"provider": "workable", "url": "https://apply.workable.com/example%2fother/j/abc123def"},
            {"provider": "workable", "url": "https://apply.workable.com/exampleco/j/abc123def/apply"},
            {"provider": "workable", "url": "https://apply.workable.com/exampleco/j/abc"},
            {"provider": "workable", "url": "https://jobs.workable.com/view/exampleco/abc123def"},
            {
                "provider": "workable",
                "url": "https://apply.workable.com/exampleco/j/abc123def",
                "tenant": "other",
            },
            {
                "provider": "workable",
                "url": "https://apply.workable.com/exampleco/j/abc123def",
                "requisition": "other",
            },
        )
        for route in invalid_routes:
            with self.subTest(route=route):
                self.assertIsNone(normalize_route("workable", route))

    def test_static_fixture_analysis_is_deterministic_and_requires_dom_inspection(self):
        with patch("socket.create_connection", side_effect=AssertionError("network forbidden")), \
                patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")):
            first = analyze_application_form(
                "workable", FIXTURE_BYTES, route_url=CANONICAL_ROUTE,
            )
            second = analyze_application_form(
                "workable", FIXTURE_BYTES, route_url=CANONICAL_ROUTE,
            )
            off_host = analyze_application_form(
                "workable", FIXTURE_BYTES,
                route_url="https://apply.workable.com.attacker.test/exampleco/j/abc123def",
            )
        expected = {
            "status": "REVIEW_REQUIRED",
            "reason": "DOM_INSPECTION_REQUIRED",
            "fields": [],
        }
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

    def test_analyze_page_fixture_is_deterministic_value_free_and_review_gated(self):
        page = _FixturePage(FIXTURE_HTML)
        first = self.adapter.analyze_page(page)
        second = self.adapter.analyze_page(page)
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "PASS", first)
        self.assertIsNone(first["reason"])
        self.assertEqual(
            [field["name"] for field in first["fields"]],
            ["full_name", "email", "phone", "resume", "custom_question", "gender"],
        )
        for field in first["fields"]:
            self.assertNotIn("value", field)
            for key in ("visible", "editable", "interactive"):
                self.assertIs(type(field[key]), bool)
        serialized = json.dumps(first, sort_keys=True)
        for marker in PRIVATE_MARKERS:
            self.assertNotIn(marker, serialized)
        self.assertNotIn("submission", serialized)
        self.assertNotIn("confirmation", serialized)
        self.assertTrue(self.adapter.requires_human_review(first))
        self.assertEqual(page.control_state_calls, 2)

    def test_analyze_page_accepts_known_contact_controls_without_review(self):
        markup = (
            "<form>"
            '<input id="full_name" name="full_name" type="text" aria-label="Full name">'
            '<input id="email" name="email" type="email" aria-label="Email">'
            "</form>"
        )
        page = _FixturePage(markup)
        analysis = self.adapter.analyze_page(page)
        self.assertEqual(analysis["status"], "PASS", analysis)
        self.assertFalse(self.adapter.requires_human_review(analysis))

    def test_element_form_ownership_controls_external_and_foreign_owners(self):
        explicit_owner = (
            '<form id="workable-application">'
            '<input id="full_name" name="full_name" type="text" '
            'aria-label="Full name" form="workable-application">'
            '<input id="email" name="email" type="email" aria-label="Email">'
            "</form>"
        )
        analysis = self.adapter.analyze_page(_FixturePage(explicit_owner))
        self.assertEqual(analysis["status"], "PASS", analysis)
        self.assertEqual(
            [field["id"] for field in analysis["fields"]],
            ["full_name", "email"],
        )
        self.assertFalse(self.adapter.requires_human_review(analysis))

        external_outside = (
            '<form id="workable-application">'
            '<input id="full_name" name="full_name" type="text" '
            'aria-label="Full name"></form>'
            '<input id="email" name="email" type="email" aria-label="Email" '
            'form="workable-application">'
        )
        external_page = _FixturePage(external_outside)
        external_analysis = self.adapter.analyze_page(external_page)
        self.assertEqual(external_analysis, {
            "status": "UNKNOWN",
            "reason": "CONTROL_INTERACTIVITY_COUNT_CHANGED",
            "fields": [],
        })
        self.assertEqual(external_page.control_state_calls, 1)
        self.assertTrue(self.adapter.requires_human_review(external_analysis))

        foreign_outside = (
            '<form id="workable-application">'
            '<input id="full_name" name="full_name" type="text" '
            'aria-label="Full name"></form>'
            '<input id="email" name="email" type="email" aria-label="Email" '
            'form="missing-form">'
        )
        foreign_page = _FixturePage(foreign_outside)
        foreign_analysis = self.adapter.analyze_page(foreign_page)
        self.assertEqual(foreign_analysis["status"], "UNKNOWN")
        self.assertEqual(foreign_analysis["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
        self.assertEqual(
            [field["id"] for field in foreign_analysis["fields"]],
            ["full_name"],
        )
        self.assertTrue(foreign_analysis["fields"][0]["ambiguous"])
        self.assertEqual(foreign_page.control_state_calls, 0)
        self.assertTrue(self.adapter.requires_human_review(foreign_analysis))

    def test_disabled_fieldset_first_legend_and_disabled_only_fail_closed(self):
        disabled_only = (
            '<form id="workable-application">'
            '<input id="disabled_email" name="email" type="email" '
            'aria-label="Email" disabled></form>'
        )
        disabled_page = _FixturePage(disabled_only)
        self.assertEqual(self.adapter.analyze_page(disabled_page), {
            "status": "UNKNOWN",
            "reason": "NO_FORM_CONTROLS",
            "fields": [],
        })
        self.assertEqual(disabled_page.control_state_calls, 0)

        first_legend = (
            '<form id="workable-application"><fieldset disabled><legend>'
            '<input id="legend_email" name="email" type="email" '
            'aria-label="Email"></legend>'
            '<input id="blocked_phone" name="phone" type="tel" '
            'aria-label="Phone"></fieldset></form>'
        )
        legend_page = _FixturePage(first_legend)
        legend_analysis = self.adapter.analyze_page(legend_page)
        self.assertEqual(legend_analysis, {
            "status": "UNKNOWN",
            "reason": "CONTROL_INTERACTIVITY_COUNT_CHANGED",
            "fields": [],
        })
        self.assertEqual(legend_page.control_state_calls, 1)
        self.assertTrue(self.adapter.requires_human_review(legend_analysis))

    def test_duplicate_control_and_form_identifiers_fail_closed(self):
        duplicate_controls = (
            '<form id="workable-application">'
            '<input id="duplicate" name="full_name" type="text" '
            'aria-label="Full name">'
            '<input id="duplicate" name="email" type="email" aria-label="Email">'
            "</form>"
        )
        duplicate_page = _FixturePage(duplicate_controls)
        duplicate_analysis = self.adapter.analyze_page(duplicate_page)
        self.assertEqual(duplicate_analysis["status"], "UNKNOWN")
        self.assertEqual(
            duplicate_analysis["reason"], "AMBIGUOUS_CONTROL_IDENTITY",
        )
        self.assertEqual(
            [field["id"] for field in duplicate_analysis["fields"]],
            ["duplicate", "duplicate"],
        )
        self.assertTrue(all(
            field["ambiguous"] for field in duplicate_analysis["fields"]
        ))
        self.assertEqual(duplicate_page.control_state_calls, 0)

        duplicate_form = (
            '<div id="workable-application"></div>'
            '<form id="workable-application">'
            '<input id="email" name="email" type="email" aria-label="Email">'
            "</form>"
        )
        form_page = _FixturePage(duplicate_form)
        self.assertEqual(self.adapter.analyze_page(form_page), {
            "status": "UNKNOWN",
            "reason": "AMBIGUOUS_FORM",
            "fields": [],
        })
        self.assertEqual(form_page.control_state_calls, 0)

    def test_custom_accessible_prompt_overrides_known_email_identity(self):
        cases = (
            (
                '<input id="email" name="email" type="email" '
                'aria-label="Why do you want to work here?" required>',
                "aria_label",
            ),
            (
                '<input id="email" name="email" type="email" '
                'placeholder="Why do you want to work here?" required>',
                "placeholder",
            ),
            (
                '<input id="email" name="email" type="email" placeholder="Email" '
                'aria-label="Why do you want to work here?" required>',
                "aria_label",
            ),
        )
        for markup, prompt_key in cases:
            with self.subTest(prompt_key=prompt_key, markup=markup):
                page = _FixturePage(f"<form>{markup}</form>")
                analysis = self.adapter.analyze_page(page)
                self.assertEqual(analysis["status"], "PASS", analysis)
                self.assertEqual(analysis["fields"][0]["sensitivity"], "STANDARD")
                self.assertIn("Why do you want to work here?",
                              analysis["fields"][0][prompt_key])
                self.assertTrue(self.adapter.requires_human_review(analysis))

    def test_known_label_cannot_override_custom_accessible_prompts(self):
        base = {
            "tag": "input", "input_type": "email", "id": "email", "name": "email",
            "labels": ["Email"], "sensitivity": "STANDARD", "ambiguous": False,
            "visible": True, "editable": True, "interactive": True,
        }
        blocked = (
            {**base, "aria_label": "Why do you want to work here?"},
            {**base, "placeholder": "Why do you want to work here?"},
            {**base, "placeholder": "Email",
             "aria_label": "Why do you want to work here?"},
        )
        for field in blocked:
            with self.subTest(field=field):
                self.assertTrue(self.adapter.requires_human_review({
                    "status": "PASS", "fields": [field],
                }))
        allowed = {
            **base, "placeholder": "Email", "aria_label": "Email address",
        }
        self.assertFalse(self.adapter.requires_human_review({
            "status": "PASS", "fields": [allowed],
        }))

    def test_challenge_protected_fixture_fails_closed_without_value_or_actions(self):
        page = _FixturePage(FIXTURE_HTML, challenge_count=1)
        analysis = self.adapter.analyze_page(page)
        self.assertEqual(analysis, {
            "status": "UNKNOWN",
            "reason": "CHALLENGE_PROTECTED_FORM",
            "fields": [],
        })
        self.assertTrue(self.adapter.requires_human_review(analysis))
        self.assertEqual(page.control_state_calls, 0)

    def test_control_metadata_identity_change_fails_closed(self):
        page = _FixturePage(FIXTURE_HTML, state_overrides={
            "email": {"name": "changed_email"},
        })
        analysis = self.adapter.analyze_page(page)
        self.assertEqual(analysis, {
            "status": "UNKNOWN",
            "reason": "FORM_CONTROL_METADATA_CHANGED",
            "fields": [],
        })
        self.assertTrue(self.adapter.requires_human_review(analysis))


if __name__ == "__main__":
    unittest.main()
