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
        outside = observe_rendered_form(
            f"<img alt='' src='{_data_uri_png(20, 20)}'><form style='height:120px'></form>",
            capture_screenshot=True,
        )
        self.assertEqual(outside.status, STATUS_UNCERTAIN)
        self.assertEqual(outside.reason, "OBSERVER_SCREENSHOT_EMPTY")
        self.assertIsNone(outside.screenshot_png)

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

    def test_accessible_svg_image_and_role_labels_suppress_screenshot(self):
        tiny_uri = _data_uri_png(120, 60)
        cases = (
            (
                "svg_text",
                "<form><svg width='200' height='60'>"
                "<text x='10' y='30'>Email address</text></svg></form>",
                AVAILABLE_USABLE,
                AVAILABLE_USABLE,
            ),
            (
                "svg_title_role_img",
                "<form><svg width='200' height='60' role='img'>"
                "<title>Email address</title><rect width='100' height='40'/></svg></form>",
                AVAILABLE_ABSENT,
                AVAILABLE_USABLE,
            ),
            (
                "img_aria_label",
                f"<form><img aria-label='Email address' width='120' height='60' src='{tiny_uri}'></form>",
                AVAILABLE_ABSENT,
                AVAILABLE_USABLE,
            ),
            (
                "img_title",
                f"<form><img title='Email address' width='120' height='60' src='{tiny_uri}'></form>",
                AVAILABLE_ABSENT,
                AVAILABLE_USABLE,
            ),
            (
                "div_role_img_aria_label",
                "<form><div role='img' aria-label='Email address' "
                "style='width:120px;height:60px'></div></form>",
                AVAILABLE_ABSENT,
                AVAILABLE_USABLE,
            ),
        )
        for name, body, expected_dom, expected_ax in cases:
            with self.subTest(case=name):
                observed = observe_rendered_form(
                    f"<!doctype html><html><body>{body}</body></html>",
                    capture_screenshot=True,
                )
                self.assertEqual(observed.status, STATUS_OBSERVED, observed.reason)
                self.assertEqual(observed.dom_available, expected_dom)
                self.assertEqual(observed.accessibility_available, expected_ax)
                self.assertIsNone(observed.screenshot_png)

    def test_canvas_without_scripts_fails_closed_without_screenshot(self):
        html = (
            "<!doctype html><html><body>"
            "<form><canvas aria-label='Email address' width='120' height='60'></canvas></form>"
            "</body></html>"
        )
        observed = observe_rendered_form(html, capture_screenshot=True)
        self.assertEqual(observed.status, STATUS_UNCERTAIN)
        self.assertEqual(observed.reason, "OBSERVER_SCREENSHOT_EMPTY")
        self.assertIsNone(observed.dom_available)
        self.assertIsNone(observed.accessibility_available)
        self.assertIsNone(observed.screenshot_png)


class FormRenderedObserverWorkerBrowserTests(unittest.TestCase):
    def setUp(self):
        import copy
        import tempfile
        from pathlib import Path
        from sqlalchemy import update
        from fixtures.mock_server import fixture_server
        from packages.persistence import models as m
        from packages.persistence.store import Store
        from services.discovery.pipeline import discover
        from services.documents.generate import prepare
        from tests.integration.test_spine import PROFILE

        self._temp = tempfile.TemporaryDirectory()
        root = Path(self._temp.name)
        self.store = Store(f"sqlite:///{(root / 'observer-worker.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.addCleanup(self._temp.cleanup)
        self.addCleanup(self.store.engine.dispose)

        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs("fixture")
                       if row["requisition"] == "B")
            self.application_id = prepare(self.store, job["id"], "fixture", root)
        application = self.store.application(self.application_id)
        self.profile_id = "fixture"
        self.route_id = application["route_id"]
        self.route_url = "https://boards.greenhouse.io/example/jobs/12345"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.route_id,
            ).values(
                provider="greenhouse", tenant="example", requisition="12345",
                url=self.route_url,
            ))

    def _enqueue_operation(self, request_id, fingerprint):
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import select
        from packages.persistence import models as m
        from packages.persistence.store import identity, now

        params = {
            "profile_id": self.profile_id,
            "application_id": self.application_id,
            "route_id": self.route_id,
            "route_url": self.route_url,
            "provider": "greenhouse",
            "request_id": request_id,
            "input_fingerprint": fingerprint,
        }
        operation_id = identity("APPLICATION_FORM_REVIEW", self.application_id, params)
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id,
                kind="APPLICATION_FORM_REVIEW",
                entity_id=self.application_id,
                params=params,
                state="RUNNING",
                error=None,
                updated_at=now(),
                attempt_count=1,
                cancel_requested=False,
                lease_expires_at=(
                    datetime.now(timezone.utc) + timedelta(minutes=2)
                ).isoformat(),
                last_attempt_at=now(),
            ))
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

    def test_real_observer_through_handle_form_review_enforces_precedence_and_review_only_ocr(self):
        from pathlib import Path
        from unittest.mock import patch

        from services.applications import form_ocr
        from services.applications.form_source_precedence import (
            OCR_FALLBACK_ELIGIBLE,
            SOURCE_DATA_AVAILABLE,
        )
        from workers.application_form_review import handle_form_review

        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        uri = _data_uri_png(320, 180)
        accessible_cases = (
            (
                "svg-text",
                "<!doctype html><html><body><form>"
                "<svg width='200' height='60'><text x='10' y='30'>Email</text></svg>"
                "</form></body></html>",
            ),
            (
                "img-aria",
                "<!doctype html><html><body><form>"
                f"<img aria-label='Email address' width='320' height='180' src='{uri}'>"
                "</form></body></html>",
            ),
        )
        forbidden = lambda *args, **kwargs: self.fail("OCR must not run when structured data exists")
        for idx, (label, html) in enumerate(accessible_cases):
            with self.subTest(case=label):
                operation = self._enqueue_operation(
                    f"real-obs-skip-{label}", f"d{idx}" * 32,
                )
                with (
                    patch("workers.application_form_review.analyze_application_form",
                          return_value=empty_analysis),
                    patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
                    patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
                ):
                    result = handle_form_review(
                        self.store, operation,
                        fetch_html=lambda _url, body=html: body,
                        check=lambda: None,
                        observe_rendered_form=observe_rendered_form,
                    )
                self.assertEqual(result["status"], "REVIEW_REQUIRED")
                self.assertEqual(result["source_precedence"], SOURCE_DATA_AVAILABLE)
                self.assertIsNone(result["ocr"])

        inaccessible_html = (
            "<!doctype html><html><body style='margin:0'>"
            "<form style='display:inline-block;margin:0'>"
            f"<img src='{uri}' width='320' height='180' style='display:block'>"
            "</form></body></html>"
        )
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = (
            header + "\n"
            "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\n"
            "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t95\taddress\n"
        )
        tool_calls = []

        def stub_tool(executable, args, timeout, check=None):
            captured = Path(args[0]).read_bytes()
            self.assertTrue(validate_screenshot_png(captured))
            tool_calls.append(len(captured))
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")

        ocr_operation = self._enqueue_operation("real-obs-ocr", "e9" * 32)
        with (
            patch("workers.application_form_review.analyze_application_form",
                  return_value=empty_analysis),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which",
                  side_effect=lambda name: "/fake/" + name),
            patch("services.applications.form_ocr._run_tool", side_effect=stub_tool),
        ):
            result = handle_form_review(
                self.store, ocr_operation,
                fetch_html=lambda _url: inaccessible_html,
                check=lambda: None,
                observe_rendered_form=observe_rendered_form,
            )

        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["analysis"]["reason"], "OCR_FALLBACK_REVIEW_REQUIRED")
        self.assertEqual(result["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertTrue(result["ocr"]["invoked"])
        self.assertEqual(
            result["ocr"]["lines"],
            [{"text": "Email address", "confidence": 95}],
        )
        self.assertEqual(self.store.count("application_attempts"), 0)


if __name__ == "__main__":
    unittest.main()
