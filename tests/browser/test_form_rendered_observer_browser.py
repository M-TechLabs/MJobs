"""Headless Chromium tests for offline rendered DOM/AX observation (MJ-REQ-131)."""
import base64
import unittest

from fixtures.form_scans import custom_rendered_form
from services.applications.form_rendered_observer import (
    AVAILABLE_ABSENT,
    AVAILABLE_USABLE,
    STATUS_OBSERVED,
    STATUS_UNCERTAIN,
    observe_rendered_form,
    validate_screenshot_png,
)


def _data_uri_png(width=600, height=320):
    png = custom_rendered_form(width=width, height=height)
    encoded = base64.b64encode(png).decode("ascii")
    return f"data:image/png;base64,{encoded}"


class FormRenderedObserverBrowserTests(unittest.TestCase):
    def test_image_only_form_without_alt_or_scripts_is_absent_and_captures_png(self):
        uri = _data_uri_png(600, 320)
        html = (
            "<!doctype html><html><body style='margin:0'>"
            f"<form style='display:inline-block;margin:0'>"
            f"<img src='{uri}' width='600' height='320' style='display:block'>"
            "</form></body></html>"
        )
        observed = observe_rendered_form(html, capture_screenshot=True)
        self.assertEqual(observed.status, STATUS_OBSERVED, observed.reason)
        self.assertEqual(observed.dom_available, AVAILABLE_ABSENT)
        self.assertEqual(observed.accessibility_available, AVAILABLE_ABSENT)
        self.assertTrue(validate_screenshot_png(observed.screenshot_png))

    def test_image_only_form_with_alt_text_is_usable_and_skips_screenshot(self):
        uri = _data_uri_png(300, 160)
        html = (
            "<!doctype html><html><body>"
            f"<form><img src='{uri}' alt='Email address' width='300' height='160'></form>"
            "</body></html>"
        )
        observed = observe_rendered_form(html, capture_screenshot=True)
        self.assertEqual(observed.status, STATUS_OBSERVED, observed.reason)
        self.assertEqual(observed.dom_available, AVAILABLE_ABSENT)
        self.assertEqual(observed.accessibility_available, AVAILABLE_USABLE)
        self.assertIsNone(observed.screenshot_png)

    def test_rendered_controls_and_visible_text_report_usable_without_screenshot(self):
        controls_html = (
            "<!doctype html><html><body>"
            "<form><label for='e'>Email</label><input id='e' type='email'></form>"
            "</body></html>"
        )
        controls = observe_rendered_form(controls_html, capture_screenshot=True)
        self.assertEqual(controls.status, STATUS_OBSERVED, controls.reason)
        self.assertEqual(controls.dom_available, AVAILABLE_USABLE)
        self.assertEqual(controls.accessibility_available, AVAILABLE_USABLE)
        self.assertIsNone(controls.screenshot_png)

        text_html = (
            "<!doctype html><html><body><form><p>Application instructions</p></form></body></html>"
        )
        text = observe_rendered_form(text_html, capture_screenshot=True)
        self.assertEqual(text.status, STATUS_OBSERVED, text.reason)
        self.assertEqual(text.dom_available, AVAILABLE_USABLE)
        self.assertEqual(text.accessibility_available, AVAILABLE_USABLE)
        self.assertIsNone(text.screenshot_png)

    def test_scripted_canvas_is_uncertain_because_scripts_never_execute(self):
        html = (
            "<!doctype html><html><body>"
            "<form><canvas id='c' width='320' height='80'></canvas></form>"
            "<script>window.__mjobsShouldNotRun = true;</script>"
            "</body></html>"
        )
        observed = observe_rendered_form(html, capture_screenshot=True)
        self.assertEqual(observed.status, STATUS_UNCERTAIN)
        self.assertEqual(observed.reason, "OBSERVER_SCRIPT_PRESENT")
        self.assertIsNone(observed.dom_available)
        self.assertIsNone(observed.accessibility_available)
        self.assertIsNone(observed.screenshot_png)

    def test_external_subresource_is_blocked_and_held_uncertain(self):
        html = (
            "<!doctype html><html><body>"
            "<form><img src='https://external.example.invalid/form.png'></form>"
            "</body></html>"
        )
        observed = observe_rendered_form(html, capture_screenshot=True)
        self.assertEqual(observed.status, STATUS_UNCERTAIN)
        self.assertEqual(observed.reason, "OBSERVER_EXTERNAL_RESOURCE_BLOCKED")
        self.assertIsNone(observed.dom_available)
        self.assertIsNone(observed.accessibility_available)
        self.assertIsNone(observed.screenshot_png)

    def test_hidden_control_and_challenge_nodes_are_held_uncertain(self):
        hidden_html = (
            "<!doctype html><html><body>"
            "<form><div style='display:none'><input id='h' type='text'></div></form>"
            "</body></html>"
        )
        hidden = observe_rendered_form(hidden_html, capture_screenshot=True)
        self.assertEqual(hidden.status, STATUS_UNCERTAIN)
        self.assertEqual(hidden.reason, "OBSERVER_HIDDEN_CONTROLS_PRESENT")
        self.assertIsNone(hidden.screenshot_png)

        challenge_html = (
            "<!doctype html><html><body>"
            "<form><div class='cf-turnstile' data-sitekey='abc'></div></form>"
            "</body></html>"
        )
        challenge = observe_rendered_form(challenge_html, capture_screenshot=True)
        self.assertEqual(challenge.status, STATUS_UNCERTAIN)
        self.assertEqual(challenge.reason, "OBSERVER_CHALLENGE_DETECTED")
        self.assertIsNone(challenge.screenshot_png)

    def test_empty_or_ambiguous_form_boundary_holds_without_screenshot(self):
        empty_form = "<!doctype html><html><body><form></form></body></html>"
        empty = observe_rendered_form(empty_form, capture_screenshot=True)
        self.assertEqual(empty.status, STATUS_UNCERTAIN)
        self.assertEqual(empty.reason, "OBSERVER_SCREENSHOT_EMPTY")
        self.assertIsNone(empty.screenshot_png)

        two_forms = (
            "<!doctype html><html><body>"
            "<form><img width='10' height='10' src='" + _data_uri_png(20, 20) + "'></form>"
            "<form><img width='10' height='10' src='" + _data_uri_png(20, 20) + "'></form>"
            "</body></html>"
        )
        ambiguous = observe_rendered_form(two_forms, capture_screenshot=True)
        self.assertEqual(ambiguous.status, STATUS_UNCERTAIN)
        self.assertEqual(ambiguous.reason, "OBSERVER_FORM_BOUNDARY_AMBIGUOUS")
        self.assertIsNone(ambiguous.screenshot_png)


if __name__ == "__main__":
    unittest.main()
