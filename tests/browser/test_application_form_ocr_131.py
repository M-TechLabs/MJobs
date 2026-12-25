"""Connected Chromium test for review-only OCR provenance in form review UI (MJ-REQ-131)."""
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
import uuid

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.applications import form_ocr
from services.applications.form_ocr import validate_form_ocr_result
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
LEVER_ROUTE = "https://jobs.lever.co/example/12345678-abcd-1234-abcd-1234567890ab"
PRIVATE_OCR_MARKER = "PRIVATE-OCR-DECOY@example.invalid"


def _seed_ocr_review_receipt(store, *, profile_id, application_id, route_id,
                             route_url, source_precedence, ocr):
    profile_version = str(store.profile(profile_id)["version"])
    frozen = {
        "profile_id": profile_id,
        "application_id": application_id,
        "route_id": route_id,
        "route_url": route_url,
        "provider": "lever",
        "profile_version": profile_version,
    }
    fingerprint = hashlib.sha256(json.dumps(
        frozen, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")).hexdigest()
    request_id = f"ocr-review-{uuid.uuid4().hex}"
    operation_id = uuid.uuid4().hex
    timestamp = now()
    validated_ocr = validate_form_ocr_result(ocr)
    params = {
        **frozen,
        "request_id": request_id,
        "input_fingerprint": fingerprint,
        "admitted_at": timestamp,
    }
    payload = {
        "operation_id": operation_id,
        "request_id": request_id,
        "input_fingerprint": fingerprint,
        "profile_id": profile_id,
        "route_id": route_id,
        "provider": "lever",
        "analysis": {
            "status": "REVIEW_REQUIRED",
            "reason": None,
            "fields": [],
        },
        "source_precedence": source_precedence,
        "ocr": validated_ocr,
    }
    with store.engine.begin() as connection:
        connection.execute(m.operations.insert().values(
            id=operation_id,
            kind="APPLICATION_FORM_REVIEW",
            entity_id=application_id,
            state="COMPLETED",
            params=params,
            attempt_count=1,
            completed_at=timestamp,
            updated_at=timestamp,
        ))
        connection.execute(m.audit.insert().values(
            id=uuid.uuid4().hex,
            action="APPLICATION_FORM_REVIEW",
            entity_id=application_id,
            payload=payload,
            timestamp=timestamp,
        ))
    return request_id, operation_id


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ApplicationFormOcrReviewBrowserTests(unittest.TestCase):
    def test_custom_rendered_canvas_has_no_dom_or_accessibility_text(self):
        html = (
            "<!doctype html><html><body>"
            "<canvas id='c' width='320' height='80'></canvas>"
            "<script>"
            "const ctx = document.getElementById('c').getContext('2d');"
            "ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, 320, 80);"
            "ctx.fillStyle = '#000'; ctx.font = '20px sans-serif';"
            "ctx.fillText('Custom Rendered Question', 12, 48);"
            "</script></body></html>"
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 400, "height": 160})
            page.set_content(html, wait_until="domcontentloaded")
            body_text = page.inner_text("body").strip()
            inputs_count = page.locator("input, textarea, select").count()
            aria_snapshot = page.locator("body").aria_snapshot()
            png_bytes = page.locator("#c").screenshot(type="png")
            browser.close()
        self.assertEqual(body_text, "")
        self.assertEqual(inputs_count, 0)
        self.assertNotIn("Custom Rendered Question", aria_snapshot)
        self.assertTrue(png_bytes.startswith(b"\x89PNG"))

    def test_ocr_uncertain_provenance_renders_safely_and_persists_across_reload(self):
        digest = "b" * 64
        ocr = {
            "status": "REVIEW_REQUIRED",
            "reason": "OCR_TEXT_UNCERTAIN",
            "invoked": True,
            "source_precedence": "OCR_FALLBACK_ELIGIBLE",
            "engine": "tesseract",
            "language": "eng",
            "page_segmentation": 6,
            "input_sha256": digest,
            "image_width": 640,
            "image_height": 240,
            "line_count": 2,
            "word_count": 6,
            "confidence_min": 52,
            "confidence_mean": 64,
            "truncated": False,
            "redacted": True,
            "lines": [
                {"text": "Custom Rendered Question", "confidence": 76},
                {"text": PRIVATE_OCR_MARKER, "confidence": 52},
            ],
        }
        self._assert_ocr_provenance_readback(
            source_precedence="OCR_FALLBACK_ELIGIBLE",
            ocr=ocr,
            expected_texts=(
                "OCR fallback eligible",
                "OCR text uncertain (low confidence); review manually",
                "tesseract (eng)",
                "2 lines · 6 words",
                "min 52% · mean 64%",
                "uncertain — review manually",
                "bbbbbbbbbbbb",
                "Sensitive patterns redacted",
                "Review-only provenance",
            ),
            forbidden_texts=(PRIVATE_OCR_MARKER, "Custom Rendered Question"),
        )

    def test_ocr_skipped_provenance_renders_when_source_data_available(self):
        ocr = {
            "status": "REVIEW_REQUIRED",
            "reason": "OCR_PRECEDENCE_NOT_ELIGIBLE",
            "invoked": False,
            "source_precedence": "SOURCE_DATA_AVAILABLE",
            "engine": None,
            "language": None,
            "page_segmentation": None,
            "input_sha256": None,
            "image_width": None,
            "image_height": None,
            "line_count": 0,
            "word_count": 0,
            "confidence_min": None,
            "confidence_mean": None,
            "truncated": False,
            "redacted": False,
            "lines": [],
        }
        self._assert_ocr_provenance_readback(
            source_precedence="SOURCE_DATA_AVAILABLE",
            ocr=ocr,
            expected_texts=(
                "Source data available",
                "OCR skipped: structured source data or manual review applies",
                "No",
            ),
            forbidden_texts=("tesseract",),
        )

    def _assert_ocr_provenance_readback(
        self, *, source_precedence, ocr, expected_texts, forbidden_texts,
    ):
        with tempfile.TemporaryDirectory(prefix="mjobs-ocr-review-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'ocr-review.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(dict(PROFILE))
                with fixture_server() as fixture:
                    discover(store, fixture, "fixture")
                job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
                application_id = prepare(store, job["id"], "fixture", root)
                application = store.application(application_id)
                with store.engine.begin() as connection:
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == application["route_id"],
                    ).values(
                        provider="lever",
                        tenant="example",
                        requisition="12345678-abcd-1234-abcd-1234567890ab",
                        url=LEVER_ROUTE,
                    ))
                    connection.execute(update(m.applications).where(
                        m.applications.c.id == application_id,
                    ).values(target="REAL"))
                _seed_ocr_review_receipt(
                    store,
                    profile_id="fixture",
                    application_id=application_id,
                    route_id=application["route_id"],
                    route_url=LEVER_ROUTE,
                    source_precedence=source_precedence,
                    ocr=ocr,
                )

                app = create_app(store, "http://127.0.0.1:1", root, operation_mode="FIXTURE")
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(
                    app, log_level="error", access_log=False))
                thread = threading.Thread(
                    target=run_owned_browser_server,
                    args=(server,),
                    kwargs={"sockets": [sock]},
                    daemon=True,
                )
                thread.start()
                deadline = time.monotonic() + 10
                external_requests, browser_writes, errors = [], [], []
                try:
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated OCR form-review API did not start")
                        time.sleep(0.02)

                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context(viewport={"width": 1365, "height": 950})
                        context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external_requests.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.on("request", lambda request: (
                            browser_writes.append((request.method, urlsplit(request.url).path))
                            if request.method not in {"GET", "HEAD", "OPTIONS"} else None
                        ))

                        for _attempt in range(2):
                            if _attempt == 0:
                                page.goto(origin, wait_until="domcontentloaded")
                            else:
                                page.reload(wait_until="domcontentloaded")
                            page.get_by_role("navigation", name="Main navigation").get_by_role(
                                "button", name="Applications", exact=False,
                            ).click()
                            pipeline = page.get_by_role("region", name="Application pipeline")
                            pipeline.get_by_role("button", name=job["title"], exact=False).click()
                            review = page.get_by_role("region", name="Application form review")
                            provenance = review.locator('[aria-label="OCR review provenance"]')
                            expect(provenance).to_be_visible()
                            for expected in expected_texts:
                                expect(provenance).to_contain_text(expected)
                            html = page.content()
                            for forbidden in forbidden_texts:
                                self.assertNotIn(forbidden, html)
                            self.assertFalse(page.get_by_role(
                                "button", name="Submit application", exact=False,
                            ).count())

                        self.assertEqual(browser_writes, [])
                        self.assertEqual(external_requests, [])
                        self.assertEqual(errors, [])
                        browser.close()
                finally:
                    server.should_exit = True
                    thread.join(timeout=10)
                    sock.close()
                self.assertFalse(thread.is_alive(), "Isolated OCR review server must stop")
            finally:
                store.engine.dispose()


class ApplicationFormOcrCaptureBrowserTests(unittest.TestCase):
    @unittest.skipUnless(
        form_ocr.local_form_ocr_capability(),
        "Local form OCR requires bundled Tesseract in the supported Linux image",
    )
    def test_real_browser_capture_of_custom_mock_form_runs_product_ocr(self):
        html = (
            "<!doctype html><html><body>"
            "<form id='mock-form'><canvas id='mock-form-image' "
            "width='1200' height='720'></canvas></form>"
            "<script>"
            "const ctx = document.getElementById('mock-form-image').getContext('2d');"
            "ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, 1200, 720);"
            "ctx.fillStyle = '#000'; ctx.font = '44px sans-serif';"
            "ctx.fillText('Application form', 90, 125);"
            "ctx.fillText('Email address', 90, 255);"
            "ctx.fillText('Full name', 90, 385);"
            "ctx.fillText('Portfolio link', 90, 515);"
            "</script></body></html>"
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.set_content(html, wait_until="domcontentloaded")
            self.assertEqual(page.locator("body").inner_text().strip(), "")
            self.assertEqual(page.locator("input, textarea, select").count(), 0)
            image = page.locator("#mock-form-image").screenshot(type="png")
            browser.close()

        result = form_ocr.execute_form_ocr(
            image,
            analysis={"status": "ANALYZED", "reason": None, "fields": []},
            provider_id="local-mock",
            form_id="canvas-form",
            observation_id="headless-capture-ocr",
            dom_available="ABSENT",
            accessibility_available="ABSENT",
            trusted_server_ocr_capability=form_ocr.local_form_ocr_capability(),
        )
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_TEXT_REVIEW_REQUIRED")
        self.assertTrue(result["invoked"])
        self.assertEqual(
            (result["image_width"], result["image_height"]), (1200, 720),
        )
        recognized = " ".join(line["text"] for line in result["lines"]).casefold()
        for label in ("application form", "email address", "full name", "portfolio link"):
            self.assertIn(label, recognized)
        self.assertEqual(form_ocr.validate_form_ocr_result(result), result)


if __name__ == "__main__":
    unittest.main()
